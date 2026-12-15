#!/usr/bin/env python3
"""
Samsung TV Picture Controller for Windows

Key changes vs v1/v2:
- Ctrl+Alt+P requests Picture Off only while locally awake. The Samsung key
  toggles the panel, so repeating it during a local off intent is ignored.
- Picture wake is driven by Win32 Raw Input (WM_INPUT), not by changes in
  GetLastInputInfo(). This lets us identify the input device and avoids
  treating arbitrary timestamp changes / SendInput-style activity as a wake.
- Mouse movement alone is ignored by default; an advanced opt-in applies a
  configurable raw-motion threshold.
- Qualifying wake events are logged with the raw device path.
- GetLastInputInfo remains only for optional idle-auto-off timing.
- A Samsung WebSocket that has sat idle is proactively discarded before a key
  send so we do not first write to a connection the TV already closed.
"""

from __future__ import annotations

import argparse
import atexit
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

try:
    import winreg
except ImportError:
    winreg = None

try:
    from samsungtvws import SamsungTVWS
except ImportError:
    print("samsungtvws is not installed. Run INSTALL-ME.cmd first.", file=sys.stderr)
    raise

if os.name != "nt":
    raise SystemExit("This controller is Windows-only.")

APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "QN990FController"
CONFIG_FILE = APP_DIR / "config.json"
TOKEN_FILE = APP_DIR / "samsung-token.txt"
LOG_FILE = APP_DIR / "controller.log"
PID_FILE = APP_DIR / "controller.pid"
STATUS_FILE = APP_DIR / "status.json"
STATUS_TRAY_SCRIPT = APP_DIR / "StatusTray.ps1"
SMARTTHINGS_CREDENTIALS_FILE = (
    Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    / "@smartthings" / "cli" / "Data" / "credentials.json"
)
SMARTTHINGS_OAUTH_CLIENT_ID = "d18cf96e-c626-4433-bf51-ddbb10c5d1ed"
SMARTTHINGS_OAUTH_TOKEN_URL = (
    "https://auth-global.api.smartthings.com/oauth/token"
)
SMARTTHINGS_API_URL = "https://api.smartthings.com/v1"
SMARTTHINGS_REFRESH_WINDOW = timedelta(hours=6)
LOG_MAX_BYTES = 1_000_000
LOG_BACKUP_COUNT = 3
LOG_MAX_RECORD_CHARS = 8192

APP_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_CONFIG = {
    "control_method": "lan",
    "tv_ip": "",
    "hdmi_target": None,
    "port": 8002,
    "idle_minutes": 10.0,
    "enable_idle_off": True,
    "respect_display_required": True,
    "hotkey": "Ctrl+Alt+P",
    "picture_off_key": "KEY_PICTURE_OFF",
    "wake_key": "KEY_RETURN",
    "wake_guard_ms": 800,
    "poll_interval_ms": 50,
    "socket_timeout_seconds": 5.0,
    "key_press_delay_seconds": 0.05,
    "remote_name": "Samsung-TV-Picture-Controller",
    "connection_refresh_seconds": 8.0,
    "input_wake_debounce_ms": 180,
    "enable_mouse_move_wake": False,
    "mouse_wake_threshold_counts": 24,
    "mouse_motion_window_ms": 500,
    "ignored_input_device_substrings": [],
    "smartthings_cli": str(APP_DIR / "smartthings.exe"),
    "smartthings_cli_script": "",
    "smartthings_profile": "local.qn990f.picture-controller",
    "smartthings_device_id": "",
    "smartthings_command_timeout_seconds": 20.0,
    "smartthings_auth_check_interval_seconds": 1800.0,
    "enable_volume_control": True,
    "tv_volume_floor": 10,
    "tv_volume_refresh_seconds": 30.0,
}


# Query the active Windows display topology for every TV command.  A cloud
# device ID or a reachable LAN address does not prove that this PC is attached
# to the TV.  The monitor device path distinguishes two identical TV models.
class _LUID(ctypes.Structure):
    _fields_ = [("low", wintypes.DWORD), ("high", wintypes.LONG)]


class _DISPLAY_SOURCE(ctypes.Structure):
    _fields_ = [("adapter", _LUID), ("id", wintypes.DWORD),
                ("mode", wintypes.DWORD), ("status", wintypes.DWORD)]


class _DISPLAY_TARGET(ctypes.Structure):
    _fields_ = [("adapter", _LUID), ("id", wintypes.DWORD),
                ("mode", wintypes.DWORD), ("technology", ctypes.c_int),
                ("rotation", wintypes.DWORD), ("scaling", wintypes.DWORD),
                ("refresh_numerator", wintypes.DWORD),
                ("refresh_denominator", wintypes.DWORD),
                ("scanline", wintypes.DWORD), ("available", wintypes.BOOL),
                ("status", wintypes.DWORD)]


class _DISPLAY_PATH(ctypes.Structure):
    _fields_ = [("source", _DISPLAY_SOURCE), ("target", _DISPLAY_TARGET),
                ("flags", wintypes.DWORD)]


class _DISPLAY_HEADER(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("size", wintypes.DWORD),
                ("adapter", _LUID), ("id", wintypes.DWORD)]


class _DISPLAY_NAME(ctypes.Structure):
    _fields_ = [("header", _DISPLAY_HEADER), ("flags", wintypes.DWORD),
                ("technology", ctypes.c_int), ("manufacturer", ctypes.c_ushort),
                ("product", ctypes.c_ushort), ("connector", wintypes.DWORD),
                ("friendly", wintypes.WCHAR * 64),
                ("path", wintypes.WCHAR * 128)]


_SELF_TEST_HDMI_SENTINEL = object()
_HDMI_WARNING_INTERVAL_SECONDS = 30.0
_hdmi_warning_lock = threading.Lock()
_hdmi_warning_next_at = 0.0


def _registry_hdmi_identity(target_id: int, manufacturer: int,
                            product: int) -> str:
    """Resolve an active CCD target to exactly one local EDID monitor instance."""
    base = r"SYSTEM\CurrentControlSet\Enum\DISPLAY"
    matches = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as display:
            for model_index in range(winreg.QueryInfoKey(display)[0]):
                model = winreg.EnumKey(display, model_index)
                with winreg.OpenKey(display, model) as model_key:
                    for instance_index in range(winreg.QueryInfoKey(model_key)[0]):
                        instance = winreg.EnumKey(model_key, instance_index)
                        if not re.search(r"UID{}(?:_|$)".format(target_id),
                                         instance, re.IGNORECASE):
                            continue
                        try:
                            with winreg.OpenKey(model_key, instance + r"\Device Parameters") as parameters:
                                edid, _ = winreg.QueryValueEx(parameters, "EDID")
                        except OSError:
                            continue
                        if not isinstance(edid, bytes) or len(edid) < 128:
                            continue
                        # DISPLAYCONFIG_TARGET_DEVICE_NAME returns the EDID
                        # manufacturer word in host byte order.
                        if (int.from_bytes(edid[8:10], "little") != manufacturer or
                                int.from_bytes(edid[10:12], "little") != product):
                            continue
                        matches.append((base + "\\" + model + "\\" + instance).lower()
                             + "#" + hashlib.sha256(edid).hexdigest())
    except OSError as exc:
        raise RuntimeError("Could not inspect Windows monitor EDID registry") from exc
    return matches[0] if len(matches) == 1 else ""


def _canonical_hdmi_target(target_id: int, name: _DISPLAY_NAME):
    # Some Samsung drivers intermittently omit monitorDevicePath even while
    # the native active target and EDID remain unchanged. Never use that
    # optional field for binding, or the same TV could acquire two identities.
    identity = _registry_hdmi_identity(
        target_id, int(name.manufacturer), int(name.product))
    if not identity:
        return None
    return {"path": identity,
            "manufacturer": int(name.manufacturer),
            "product": int(name.product),
            "name": name.friendly}


def active_hdmi_targets(diagnostics=None, *, ddc_sources=False) -> list[dict]:
    """Return identifiable, active HDMI monitors; raise on topology errors."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    sizes = user32.GetDisplayConfigBufferSizes
    sizes.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                      ctypes.POINTER(wintypes.DWORD)]
    sizes.restype = wintypes.LONG
    query = user32.QueryDisplayConfig
    query.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                      ctypes.POINTER(_DISPLAY_PATH), ctypes.POINTER(wintypes.DWORD),
                      ctypes.c_void_p, ctypes.c_void_p]
    query.restype = wintypes.LONG
    get_name = user32.DisplayConfigGetDeviceInfo
    get_name.argtypes = [ctypes.POINTER(_DISPLAY_HEADER)]
    get_name.restype = wintypes.LONG
    for _ in range(3):
        path_count = wintypes.DWORD()
        mode_count = wintypes.DWORD()
        result = sizes(2, ctypes.byref(path_count), ctypes.byref(mode_count))
        if result:
            raise OSError(result, "GetDisplayConfigBufferSizes failed")
        paths = (_DISPLAY_PATH * max(1, path_count.value))()
        # DISPLAYCONFIG_MODE_INFO is 64 bytes in the Windows SDK; its contents
        # are unused here, but QueryDisplayConfig requires the output buffer.
        modes = ctypes.create_string_buffer(max(1, mode_count.value) * 64)
        result = query(2, ctypes.byref(path_count), paths,
                       ctypes.byref(mode_count), modes, None)
        if result == 122:  # ERROR_INSUFFICIENT_BUFFER: topology changed
            continue
        if result:
            raise OSError(result, "QueryDisplayConfig failed")
        targets = []
        active_sources = [(p.source.adapter.high, p.source.adapter.low, p.source.id)
                          for p in paths[:path_count.value] if p.flags & 1]
        for path in paths[:path_count.value]:
            name = _DISPLAY_NAME()
            name.header.type = 2  # DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME
            name.header.size = ctypes.sizeof(name)
            name.header.adapter = path.target.adapter
            name.header.id = path.target.id
            name_result = get_name(ctypes.byref(name.header))
            if diagnostics is not None:
                diagnostics.append({"path_flags": int(path.flags),
                                    "target_available": int(path.target.available),
                                    "path_technology": int(path.target.technology),
                                    "target_id": int(path.target.id),
                                    "name_result": int(name_result),
                                    "name_flags": int(name.flags),
                                    "name_technology": int(name.technology),
                                    "name": name.friendly,
                                    "path": name.path,
                                    "manufacturer": int(name.manufacturer),
                                    "product": int(name.product)})
            if not path.flags & 1 or not path.target.available or path.target.technology != 5:
                continue
            if name_result:
                continue
            if not name.flags & 4:
                continue
            target = _canonical_hdmi_target(int(path.target.id), name)
            if target is not None:
                if ddc_sources:
                    source = path.source
                    if active_sources.count((source.adapter.high, source.adapter.low, source.id)) != 1:
                        continue  # A cloned HMONITOR cannot identify a single physical sink.
                    class SourceName(ctypes.Structure):
                        _fields_ = [("header", _DISPLAY_HEADER), ("device", wintypes.WCHAR * 32)]
                    gdi = SourceName()
                    gdi.header.type, gdi.header.size = 1, ctypes.sizeof(gdi)
                    gdi.header.adapter, gdi.header.id = source.adapter, source.id
                    if get_name(ctypes.byref(gdi.header)) or not gdi.device:
                        continue
                    target["gdi"] = gdi.device
                targets.append(target)
        return targets
    raise OSError(122, "Display topology kept changing")


def hdmi_target_connected(config: dict) -> bool:
    global _hdmi_warning_next_at
    if config.get("_self_test_hdmi") is _SELF_TEST_HDMI_SENTINEL:
        return True
    bound = config.get("hdmi_target")
    if not isinstance(bound, dict) or not bound.get("path"):
        return False
    try:
        return any(target["path"] == str(bound["path"]).lower()
                   and target["manufacturer"] == bound.get("manufacturer")
                   and target["product"] == bound.get("product")
                   for target in active_hdmi_targets())
    except Exception as exc:
        now = time.monotonic()
        with _hdmi_warning_lock:
            if now >= _hdmi_warning_next_at:
                _hdmi_warning_next_at = now + _HDMI_WARNING_INTERVAL_SECONDS
                logger.warning("HDMI topology check failed; TV command blocked: %s", exc)
        return False


def bound_ddc_source(config):
    bound = config.get("hdmi_target") or {}
    matches = [item["gdi"] for item in active_hdmi_targets(ddc_sources=True)
               if all(item.get(k) == bound.get(k) for k in ("path", "manufacturer", "product"))]
    if len(matches) != 1:
        raise ValueError("No unique bound HDMI monitor for DDC")
    return matches[0]


def native_ddc_volume(config):
    def volume(current, maximum, setter, getter):
        if maximum != 100 or current > 100:
            raise ValueError("No valid 0-100 DDC speaker volume")
        return current
    return native_ddc_feature(config, 0x62, volume)


def native_ddc_feature(config, code, operation):
    """Run in a time-limited child; some monitor drivers can hang on VCP reads."""
    source = bound_ddc_source(config)
    class MonitorInfo(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("screen", wintypes.RECT), ("work", wintypes.RECT),
                    ("flags", wintypes.DWORD), ("device", wintypes.WCHAR * 32)]
    class PhysicalMonitor(ctypes.Structure):
        _fields_ = [("handle", wintypes.HANDLE), ("description", wintypes.WCHAR * 128)]
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC,
                                        ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    user = ctypes.WinDLL("user32", use_last_error=True)
    dx = ctypes.WinDLL("dxva2", use_last_error=True)
    user.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
    user.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), callback_type, wintypes.LPARAM]
    ref = ctypes.POINTER(wintypes.DWORD)
    dx.GetNumberOfPhysicalMonitorsFromHMONITOR.argtypes = [wintypes.HANDLE, ref]
    dx.GetPhysicalMonitorsFromHMONITOR.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(PhysicalMonitor)]
    dx.DestroyPhysicalMonitor.argtypes = [wintypes.HANDLE]
    dx.GetVCPFeatureAndVCPFeatureReply.argtypes = [wintypes.HANDLE, ctypes.c_ubyte, ref, ref, ref]
    dx.SetVCPFeature.argtypes = [wintypes.HANDLE, ctypes.c_ubyte, wintypes.DWORD]
    monitors = []
    @callback_type
    def visit(handle, dc, rect, param):
        info = MonitorInfo()
        info.size = ctypes.sizeof(info)
        if user.GetMonitorInfoW(handle, ctypes.byref(info)) and info.device.casefold() == source.casefold():
            monitors.append(handle)
        return True
    if not user.EnumDisplayMonitors(None, None, visit, 0) or len(monitors) != 1:
        raise ValueError("Bound GDI display is not unique")
    count, current, maximum = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
    physical = PhysicalMonitor()
    if (not dx.GetNumberOfPhysicalMonitorsFromHMONITOR(monitors[0], ctypes.byref(count))
            or count.value != 1 or not dx.GetPhysicalMonitorsFromHMONITOR(monitors[0], 1, ctypes.byref(physical))):
        raise ValueError("No unique physical monitor handle")
    try:
        def get():
            if (not dx.GetVCPFeatureAndVCPFeatureReply(physical.handle, code, None, ctypes.byref(current),
                                                       ctypes.byref(maximum))
                    or bound_ddc_source(config) != source):
                raise ValueError("Bound DDC feature unavailable")
            return current.value
        def set_level(target):
            if (bound_ddc_source(config) != source or not 0 <= target <= maximum.value
                    or not dx.SetVCPFeature(physical.handle, code, target)):
                raise ValueError("DDC feature not confirmed")
            time.sleep(.08)
        value = get()
        return operation(value, maximum.value, set_level, get)
    finally:
        dx.DestroyPhysicalMonitor(physical.handle)


class BoundedRotatingFileHandler(RotatingFileHandler):
    """Bound individual records as well as the UTF-8 files that retain them."""

    def format(self, record):
        message = super().format(record)
        if len(message) > LOG_MAX_RECORD_CHARS:
            marker = "\n...[log record truncated]...\n"
            tail = LOG_MAX_RECORD_CHARS // 4
            head = LOG_MAX_RECORD_CHARS - tail - len(marker)
            message = message[:head] + marker + message[-tail:]
        return message

    def shouldRollover(self, record):
        if self.stream is None:
            self.stream = self._open()
        if self.maxBytes <= 0:
            return False
        self.stream.seek(0, os.SEEK_END)
        # RotatingFileHandler counts characters, not encoded bytes. Also account
        # for TextIO's LF -> CRLF translation on Windows.
        message = (self.format(record) + self.terminator).replace("\n", os.linesep)
        size = len(message.encode(self.encoding, errors=self.errors or "strict"))
        return (self.stream.tell() + size >= self.maxBytes
                and os.path.isfile(self.baseFilename))


logger = logging.getLogger("QN990FController")
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = BoundedRotatingFileHandler(
        LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8", errors="backslashreplace", delay=True,
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)


def controller_logger(config):
    if config.get("_self_test_hdmi") is _SELF_TEST_HDMI_SENTINEL:
        probe_logger = logging.Logger("QN990FController.self_test")
        probe_logger.addHandler(logging.NullHandler())
        return probe_logger
    return logger


# ---------------- Win32 constants ----------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
ole32 = ctypes.WinDLL("ole32")

WM_INPUT = 0x00FF
WM_INPUT_DEVICE_CHANGE = 0x00FE
WM_HOTKEY = 0x0312
WM_DESTROY = 0x0002
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
HOTKEY_ID = 0x5199
WH_KEYBOARD_LL = 13
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
CLSCTX_ALL = 23
COINIT_APARTMENTTHREADED = 2
E_RENDER = 0
E_CONSOLE = 0
WAIT_OBJECT_0 = 0
WAIT_ABANDONED = 0x00000080
WAIT_TIMEOUT = 0x00000102
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_BASIC_LIMIT_INFORMATION_CLASS = 2
CREATE_SUSPENDED = 0x00000004

ERROR_ALREADY_EXISTS = 183
ERROR_CLASS_ALREADY_EXISTS = 1410

SYSTEM_EXECUTION_STATE = 16
ES_DISPLAY_REQUIRED = 0x00000002

# Raw Input
RIDEV_INPUTSINK = 0x00000100
RIDEV_DEVNOTIFY = 0x00002000
RID_INPUT = 0x10000003
RIDI_DEVICENAME = 0x20000007
RIM_TYPEMOUSE = 0
RIM_TYPEKEYBOARD = 1

RI_KEY_BREAK = 0x0001

RI_MOUSE_LEFT_BUTTON_DOWN = 0x0001
RI_MOUSE_RIGHT_BUTTON_DOWN = 0x0004
RI_MOUSE_MIDDLE_BUTTON_DOWN = 0x0010
RI_MOUSE_BUTTON_4_DOWN = 0x0040
RI_MOUSE_BUTTON_5_DOWN = 0x0100
RI_MOUSE_WHEEL = 0x0400
RI_MOUSE_HWHEEL = 0x0800

MOUSE_BUTTON_DOWN_MASK = (
    RI_MOUSE_LEFT_BUTTON_DOWN
    | RI_MOUSE_RIGHT_BUTTON_DOWN
    | RI_MOUSE_MIDDLE_BUTTON_DOWN
    | RI_MOUSE_BUTTON_4_DOWN
    | RI_MOUSE_BUTTON_5_DOWN
)

# HID Usage Page Generic Desktop / Mouse / Keyboard
HID_USAGE_PAGE_GENERIC = 0x01
HID_USAGE_GENERIC_MOUSE = 0x02
HID_USAGE_GENERIC_KEYBOARD = 0x06

# Modifier / lock-ish keys that should not by themselves wake the TV.
# Ignoring modifier key-down is also important when the TV is off and the user
# begins pressing Ctrl+Alt+P: P will be arbitrated with WM_HOTKEY, while Ctrl
# and Alt alone do not prematurely wake.
MODIFIER_VKS = {
    0x10,  # VK_SHIFT
    0x11,  # VK_CONTROL
    0x12,  # VK_MENU / Alt
    0x14,  # VK_CAPITAL
    0x5B,  # VK_LWIN
    0x5C,  # VK_RWIN
    0x90,  # VK_NUMLOCK
    0x91,  # VK_SCROLL
    0xA0, 0xA1,  # L/R SHIFT
    0xA2, 0xA3,  # L/R CONTROL
    0xA4, 0xA5,  # L/R ALT
}


# ---------------- Win32 structures ----------------

class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


class POINT(ctypes.Structure):
    _fields_ = [
        ("x", wintypes.LONG),
        ("y", wintypes.LONG),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", POINT),
        ("lPrivate", wintypes.DWORD),
    ]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wintypes.USHORT),
        ("usUsage", wintypes.USHORT),
        ("dwFlags", wintypes.DWORD),
        ("hwndTarget", wintypes.HWND),
    ]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", wintypes.DWORD),
        ("dwSize", wintypes.DWORD),
        ("hDevice", wintypes.HANDLE),
        ("wParam", wintypes.WPARAM),
    ]


class _RAWMOUSE_BUTTONS(ctypes.Structure):
    _fields_ = [
        ("usButtonFlags", wintypes.USHORT),
        ("usButtonData", wintypes.USHORT),
    ]


class _RAWMOUSE_UNION(ctypes.Union):
    # RAWMOUSE contains an anonymous union whose second member is itself an
    # anonymous struct. Marking "buttons" anonymous is required for ctypes to
    # expose mouse.usButtonFlags / mouse.usButtonData like the Win32 C struct.
    _anonymous_ = ("buttons",)
    _fields_ = [
        ("ulButtons", wintypes.ULONG),
        ("buttons", _RAWMOUSE_BUTTONS),
    ]


class RAWMOUSE(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("usFlags", wintypes.USHORT),
        ("u", _RAWMOUSE_UNION),
        ("ulRawButtons", wintypes.ULONG),
        ("lLastX", wintypes.LONG),
        ("lLastY", wintypes.LONG),
        ("ulExtraInformation", wintypes.ULONG),
    ]


class RAWKEYBOARD(ctypes.Structure):
    _fields_ = [
        ("MakeCode", wintypes.USHORT),
        ("Flags", wintypes.USHORT),
        ("Reserved", wintypes.USHORT),
        ("VKey", wintypes.USHORT),
        ("Message", wintypes.UINT),
        ("ExtraInformation", wintypes.ULONG),
    ]


class _RAWINPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mouse", RAWMOUSE),
        ("keyboard", RAWKEYBOARD),
    ]


class RAWINPUT(ctypes.Structure):
    _fields_ = [
        ("header", RAWINPUTHEADER),
        ("data", _RAWINPUT_UNION),
    ]


LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(
    LRESULT,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HANDLE),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HANDLE),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


# ---------------- API prototypes ----------------

user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
user32.GetLastInputInfo.restype = wintypes.BOOL

kernel32.GetTickCount.argtypes = []
kernel32.GetTickCount.restype = wintypes.DWORD

user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND
user32.GetShellWindow.argtypes = []
user32.GetShellWindow.restype = wintypes.HWND
user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT,
                                     wintypes.WPARAM, wintypes.LPARAM,
                                     wintypes.UINT, wintypes.UINT,
                                     ctypes.POINTER(ctypes.c_size_t)]
user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.MessageBoxW.argtypes = [
    wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT
]
user32.MessageBoxW.restype = ctypes.c_int

user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.DefWindowProcW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
]
user32.DefWindowProcW.restype = LRESULT

kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HANDLE,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None

user32.RegisterRawInputDevices.argtypes = [
    ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT
]
user32.RegisterRawInputDevices.restype = wintypes.BOOL
user32.GetRawInputData.argtypes = [
    ctypes.c_void_p,
    wintypes.UINT,
    wintypes.LPVOID,
    ctypes.POINTER(wintypes.UINT),
    wintypes.UINT,
]
user32.GetRawInputData.restype = wintypes.UINT
user32.GetRawInputDeviceInfoW.argtypes = [
    wintypes.HANDLE,
    wintypes.UINT,
    wintypes.LPVOID,
    ctypes.POINTER(wintypes.UINT),
]
user32.GetRawInputDeviceInfoW.restype = wintypes.UINT

kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
kernel32.ReleaseMutex.restype = wintypes.BOOL
kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
kernel32.CreateJobObjectW.restype = wintypes.HANDLE
kernel32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD
]
kernel32.SetInformationJobObject.restype = wintypes.BOOL
kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

ntdll = ctypes.WinDLL("ntdll")
ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
ntdll.NtResumeProcess.restype = wintypes.LONG

powrprof.CallNtPowerInformation.argtypes = [
    ctypes.c_int,
    wintypes.LPVOID,
    wintypes.ULONG,
    wintypes.LPVOID,
    wintypes.ULONG,
]
powrprof.CallNtPowerInformation.restype = wintypes.ULONG

HOOKPROC = ctypes.WINFUNCTYPE(
    LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HANDLE
user32.CallNextHookEx.argtypes = [
    wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL
user32.PeekMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND,
                               wintypes.UINT, wintypes.UINT, wintypes.UINT]
user32.PeekMessageW.restype = wintypes.BOOL
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

ole32.CLSIDFromString.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(GUID)]
ole32.CLSIDFromString.restype = wintypes.LONG
ole32.CoInitializeEx.argtypes = [wintypes.LPVOID, wintypes.DWORD]
ole32.CoInitializeEx.restype = wintypes.LONG
ole32.CoUninitialize.argtypes = []
ole32.CoUninitialize.restype = None
ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(GUID), wintypes.LPVOID, wintypes.DWORD,
    ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
]
ole32.CoCreateInstance.restype = wintypes.LONG


def self_test_structures() -> tuple[bool, str]:
    """
    Catch ctypes layout and default input-policy regressions before install.
    """
    probe = volume = None
    try:
        mouse = RAWMOUSE()
        mouse.usButtonFlags = RI_MOUSE_LEFT_BUTTON_DOWN
        mouse.usButtonData = 123
        mouse.lLastX = 7
        mouse.lLastY = -3

        if int(mouse.usButtonFlags) != RI_MOUSE_LEFT_BUTTON_DOWN:
            return False, "RAWMOUSE.usButtonFlags alias failed"
        if int(mouse.usButtonData) != 123:
            return False, "RAWMOUSE.usButtonData alias failed"
        if int(mouse.lLastX) != 7 or int(mouse.lLastY) != -3:
            return False, "RAWMOUSE motion fields failed"

        # On 32/64-bit Windows the Win32 RAWMOUSE layout is 24 bytes.
        size = ctypes.sizeof(RAWMOUSE)
        if size != 24:
            return False, f"Unexpected RAWMOUSE size {size}; expected 24"

        class ProbeTV:
            def __init__(self):
                self.set_volumes = []
                self.keys = []
                self.volume_set = threading.Event()

            def get_volume(self):
                return None

            def send(self, key):
                self.keys.append(key)
                return True

            def set_volume(self, value):
                self.set_volumes.append(value)
                self.volume_set.set()
                return True

            def close(self):
                pass

        probe_tv = ProbeTV()
        probe_config = DEFAULT_CONFIG.copy()
        probe_config["tv_ip"] = "127.0.0.1"
        probe_config["_self_test_hdmi"] = _SELF_TEST_HDMI_SENTINEL
        probe_config["enable_volume_control"] = False
        probe = Controller(probe_config, tv_client=probe_tv)
        probe._set_picture_off_state(True)
        probe.handle_raw_input(
            {"kind": "mouse_move", "device": "self-test", "dx": 1000, "dy": 1000}
        )
        if probe.pending_input_wake_at != 0.0 or probe.mouse_motion:
            return False, "Default mouse-movement wake suppression failed"

        probe.config["enable_mouse_move_wake"] = True
        probe.handle_raw_input(
            {"kind": "mouse_move", "device": "self-test", "dx": 1000, "dy": 1000}
        )
        if probe.pending_input_wake_at <= 0.0:
            return False, "Opt-in mouse-movement wake self-test failed"

        probe._set_picture_off_state(False)
        probe.handle_hotkey()
        probe.hotkey_input_suppress_until = 0.0
        probe.handle_raw_input({
            "kind": "keyboard", "device": "self-test", "keydown": True,
            "vkey": ord("P"),
        })
        probe.handle_hotkey()
        if probe_tv.keys != ["KEY_PICTURE_OFF"] or probe.pending_input_wake_at != 0.0:
            return False, "Repeated Picture Off hotkey toggle protection failed"
        volume = VolumeCoordinator(probe_config, probe_tv, event_logger=controller_logger(probe_config))
        with volume._lock:
            volume._tv_volume = 11
        if not volume.handle_key("down") or volume.handle_key("down"):
            return False, "TV volume-floor routing self-test failed"
        if not probe_tv.volume_set.wait(1.0) or probe_tv.set_volumes != [10]:
            return False, "Explicit TV volume target self-test failed"
        if volume.handle_key("up", False) or not volume.handle_key("up", True):
            return False, "System volume-maximum routing self-test failed"

        endpoint = WindowsEndpointVolume()
        try:
            endpoint.open()
            endpoint.is_max()
        finally:
            endpoint.close()

        return True, (
            f"Controller self-test passed (RAWMOUSE size={size}; "
            "mouse movement disabled by default; volume routing and endpoint passed)"
        )
    except Exception as exc:
        return False, f"Controller self-test failed: {exc!r}"
    finally:
        if volume is not None:
            volume.stop()
        if probe is not None:
            probe.stop()


# ---------------- General helpers ----------------

def get_last_input_tick() -> int:
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(info)
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(info.dwTime)


def get_idle_ms() -> int:
    now = int(kernel32.GetTickCount())
    return (now - get_last_input_tick()) & 0xFFFFFFFF


def display_is_explicitly_required() -> bool:
    state = wintypes.ULONG(0)
    status = powrprof.CallNtPowerInformation(
        SYSTEM_EXECUTION_STATE,
        None,
        0,
        ctypes.byref(state),
        ctypes.sizeof(state),
    )
    if status != 0:
        logger.debug("CallNtPowerInformation failed with status %s", status)
        return False
    return bool(int(state.value) & ES_DISPLAY_REQUIRED)


def _guid(text: str) -> GUID:
    value = GUID()
    result = ole32.CLSIDFromString(text, ctypes.byref(value))
    if result < 0:
        raise OSError(f"CLSIDFromString failed: HRESULT 0x{result & 0xFFFFFFFF:08X}")
    return value


def _com_method(pointer, index, restype, *argtypes):
    vtable = ctypes.cast(
        pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
    ).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])


def _check_hresult(result, operation):
    if result < 0:
        raise OSError(f"{operation} failed: HRESULT 0x{result & 0xFFFFFFFF:08X}")


class WindowsEndpointVolume:
    CLSID_MMDEVICE_ENUMERATOR = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
    IID_IMMDEVICE_ENUMERATOR = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
    IID_IAUDIO_ENDPOINT_VOLUME = "{5CDF2C82-841E-4546-9722-0CF74078229A}"

    def __init__(self):
        self._initialized = False
        self._enumerator = ctypes.c_void_p()

    def open(self) -> None:
        result = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
        # S_OK and S_FALSE both require a matching CoUninitialize.
        if result in (0, 1):
            self._initialized = True
        elif result < 0:
            _check_hresult(result, "CoInitializeEx")

        clsid = _guid(self.CLSID_MMDEVICE_ENUMERATOR)
        iid_enumerator = _guid(self.IID_IMMDEVICE_ENUMERATOR)
        result = ole32.CoCreateInstance(
            ctypes.byref(clsid), None, CLSCTX_ALL,
            ctypes.byref(iid_enumerator), ctypes.byref(self._enumerator),
        )
        _check_hresult(result, "CoCreateInstance(MMDeviceEnumerator)")

    def _with_endpoint(self, operation):
        device = ctypes.c_void_p()
        endpoint = ctypes.c_void_p()
        get_default = _com_method(
            self._enumerator, 4, wintypes.LONG,
            ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p),
        )
        result = get_default(
            self._enumerator, E_RENDER, E_CONSOLE, ctypes.byref(device)
        )
        _check_hresult(result, "IMMDeviceEnumerator.GetDefaultAudioEndpoint")

        try:
            iid_endpoint = _guid(self.IID_IAUDIO_ENDPOINT_VOLUME)
            activate = _com_method(
                device, 3, wintypes.LONG,
                ctypes.POINTER(GUID), wintypes.DWORD, wintypes.LPVOID,
                ctypes.POINTER(ctypes.c_void_p),
            )
            result = activate(
                device, ctypes.byref(iid_endpoint), CLSCTX_ALL, None,
                ctypes.byref(endpoint),
            )
            _check_hresult(result, "IMMDevice.Activate(IAudioEndpointVolume)")

            return operation(endpoint)
        finally:
            self._release(endpoint)
            self._release(device)

    def is_max(self) -> bool:
        def read(endpoint):
            value = ctypes.c_float()
            method = _com_method(endpoint, 9, wintypes.LONG, ctypes.POINTER(ctypes.c_float))
            _check_hresult(method(endpoint, ctypes.byref(value)),
                           "IAudioEndpointVolume.GetMasterVolumeLevelScalar")
            return float(value.value) >= 0.999
        return self._with_endpoint(read)

    def step(self, direction: str) -> None:
        # Native endpoint steps, not SendInput (which cannot target an elevated
        # foreground game from our normal-integrity controller).
        def change(endpoint):
            unmute = _com_method(endpoint, 14, wintypes.LONG,
                                 wintypes.BOOL, ctypes.POINTER(GUID))
            _check_hresult(unmute(endpoint, False, None), "IAudioEndpointVolume.SetMute")
            method = _com_method(endpoint, 17 if direction == "up" else 18,
                                 wintypes.LONG, ctypes.POINTER(GUID))
            _check_hresult(method(endpoint, None), "IAudioEndpointVolume.VolumeStep")
        self._with_endpoint(change)

    @staticmethod
    def _release(pointer) -> None:
        if pointer:
            release = _com_method(pointer, 2, wintypes.ULONG)
            release(pointer)

    def close(self) -> None:
        self._release(self._enumerator)
        self._enumerator = ctypes.c_void_p()
        if self._initialized:
            ole32.CoUninitialize()
            self._initialized = False


def step_windows_volume_with_osd(direction, endpoint):
    """Let Explorer perform the step and display its native volume flyout.

    No synthetic key is generated (which would recurse into our global hotkey).
    A timeout is ambiguous: Explorer may already have applied the command, so
    never follow it with a second endpoint step.
    """
    target = user32.FindWindowW("Shell_TrayWnd", None) or user32.GetShellWindow()
    if not target:
        endpoint.step(direction)
        return
    result = ctypes.c_size_t()
    command = 10 if direction == "up" else 9  # APPCOMMAND_VOLUME_UP / DOWN
    ctypes.set_last_error(0)
    sent = user32.SendMessageTimeoutW(
        target, 0x0319, target, command << 16,
        0x0001 | 0x0002, 250, ctypes.byref(result))
    if sent:
        # The shell can forward/enqueue the action while returning zero. A
        # delivered command must never be followed by a duplicate COM step.
        return
    error = ctypes.get_last_error()
    if error == 5:  # UIPI access denied: delivery was blocked.
        endpoint.step(direction)
    else:
        logger.warning("Windows volume shell delivery uncertain (error=%s); "
                       "not applying a duplicate volume step", error)


class GlobalVolumeHotkeys:
    """Global media keys remain routable with an elevated foreground game.

    The OS hotkey registration replaces normal key volume handling, so each
    WM_HOTKEY has exactly one path: TV routing or native shell volume handling.
    """
    KEYS = {0x51A1: (VK_VOLUME_UP, "up"), 0x51A2: (VK_VOLUME_DOWN, "down")}

    def __init__(self, handler):
        self.handler = handler
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._audio_ready = threading.Event()
        self._error = None
        self._thread_id = None
        self._commands = queue.SimpleQueue()
        self._thread = None
        self._worker = None
        self._next_route_log_at = 0.0

    def start_audio_worker(self):
        self._worker = threading.Thread(target=self._run_audio,
                                        name="QN990F-VolumeAudio", daemon=True)
        self._worker.start()
        if not self._audio_ready.wait(5) or self._error is not None:
            self.close()
            raise RuntimeError("Volume audio worker unavailable") from self._error

    def install(self):
        self.start_audio_worker()
        self._thread = threading.Thread(target=self._run_hotkeys,
                                        name="QN990F-VolumeHotkeys", daemon=True)
        self._thread.start()
        if not self._ready.wait(5) or self._error is not None:
            self.close()
            raise RuntimeError("Global volume hotkeys unavailable") from self._error
        logger.info("Global volume hotkeys registered (dedicated Core Audio worker)")

    def _run_audio(self):
        endpoint = WindowsEndpointVolume()
        try:
            endpoint.open()
            self._audio_ready.set()
            while not self._stop.is_set():
                try:
                    direction = self._commands.get(timeout=0.1)
                except queue.Empty:
                    continue
                if self._stop.is_set():
                    break
                try:
                    if isinstance(direction, tuple):
                        at, ticks = direction
                        for _ in range(abs(ticks)):
                            if self._stop.is_set() or time.monotonic() - at >= .75:
                                break
                            self._route("up" if ticks > 0 else "down", endpoint)
                    else:
                        self._route(direction, endpoint)
                except Exception as exc:
                    logger.warning("Global volume-key routing failed: %r", exc)
        except Exception as exc:
            self._error = exc
        finally:
            try:
                endpoint.close()
            finally:
                self._stop.set()
                if self._thread_id:
                    user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
                self._audio_ready.set()

    def submit_native_turn(self, at, control, ticks):
        if not self._stop.is_set() and 0 < abs(ticks) <= 32 and self._commands.qsize() < 48:
            self._commands.put((at, ticks))
            logger.info("HubDeck unassigned rotary: %s ticks=%+d", control, ticks)

    def _route(self, direction, endpoint):
        at_max = direction == "up" and endpoint.is_max()
        routed_to_tv = self.handler(direction, at_max)
        if not routed_to_tv:
            step_windows_volume_with_osd(direction, endpoint)
        now = time.monotonic()
        if now >= self._next_route_log_at:
            logger.info("Volume routing source=global_hotkey direction=%s target=%s",
                        direction, "TV" if routed_to_tv else "Windows")
            self._next_route_log_at = now + 1.0

    def _run_hotkeys(self):
        registered = []
        try:
            self._thread_id = kernel32.GetCurrentThreadId()
            msg = MSG()
            # Create the thread queue before advertising readiness, so close()
            # can reliably wake a blocked GetMessage with PostThreadMessage.
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            if self._stop.is_set():
                return
            for identifier, (vkey, _) in self.KEYS.items():
                # Deliberately allow repeats from held keys and physical knobs.
                if not user32.RegisterHotKey(None, identifier, 0, vkey):
                    raise ctypes.WinError(ctypes.get_last_error())
                registered.append(identifier)
            self._ready.set()
            while not self._stop.is_set():
                result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if result <= 0:
                    if result == -1:
                        raise ctypes.WinError(ctypes.get_last_error())
                    break
                if msg.message == WM_HOTKEY and int(msg.wParam) in self.KEYS:
                    self._commands.put(self.KEYS[int(msg.wParam)][1])
        except Exception as exc:
            self._error = exc
            logger.warning("Global volume hotkey thread stopped: %r", exc)
        finally:
            for identifier in registered:
                user32.UnregisterHotKey(None, identifier)
            self._stop.set()
            self._ready.set()

    def close(self):
        self._stop.set()
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        for worker in (self._thread, self._worker):
            if worker is not None:
                worker.join(timeout=2)


class LowLevelVolumeHook:
    # Never perform display enumeration, COM activation or cloud work inside a
    # low-level hook. Windows can silently remove a hook that misses its deadline.
    SAMPLE_MAX_AGE = 0.5

    def __init__(self, handler, eligible=lambda: True):
        self.handler = handler
        self.eligible = eligible
        self.handle = None
        self._sample = (0.0, False, False)
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._error = None
        self._thread_id = None
        self._thread = None
        self._sampler = None
        self._consumed = set()
        self._callback = HOOKPROC(self._hook_proc)

    def install(self) -> None:
        self._sampler = threading.Thread(target=self._sample_endpoint,
                                         name="QN990F-VolumeSample", daemon=True)
        self._thread = threading.Thread(target=self._run_hook,
                                        name="QN990F-VolumeHook", daemon=True)
        self._sampler.start()
        self._thread.start()
        if not self._ready.wait(5.0):
            self.close()
            raise RuntimeError("Volume hook startup timed out")
        if self._error is not None:
            self.close()
            raise self._error

    def _sample_endpoint(self):
        # COM creation, access and release all belong to this worker apartment.
        endpoint = WindowsEndpointVolume()
        try:
            endpoint.open()
            while not self._stop.is_set():
                try:
                    eligible = self.eligible()
                    at_max = endpoint.is_max() if eligible else False
                    self._sample = (time.monotonic(), bool(eligible), at_max)
                except Exception:
                    self._sample = (0.0, False, False)
                self._stop.wait(0.1)
        except Exception as exc:
            logger.warning("Volume endpoint sampler unavailable: %r", exc)
        finally:
            self._sample = (0.0, False, False)
            endpoint.close()

    def _run_hook(self):
        try:
            self._thread_id = kernel32.GetCurrentThreadId()
            msg = MSG()
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            if self._stop.is_set():
                return
            self.handle = user32.SetWindowsHookExW(
                WH_KEYBOARD_LL, self._callback, kernel32.GetModuleHandleW(None), 0
            )
            if not self.handle:
                raise ctypes.WinError(ctypes.get_last_error())
            # GetMessage owns this dedicated queue, not the busy Raw Input /
            # picture-control message loop used by games' mouse traffic.
            self._ready.set()
            while not self._stop.is_set():
                result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if result <= 0:
                    if result == -1:
                        raise ctypes.WinError(ctypes.get_last_error())
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            self._error = exc
            logger.warning("Volume hook thread stopped: %r", exc)
        finally:
            if self.handle:
                user32.UnhookWindowsHookEx(self.handle)
            self.handle = None
            self._ready.set()

    def _hook_proc(self, code, wparam, lparam):
        if code >= 0 and int(wparam) in {
            WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP,
        }:
            data = ctypes.cast(
                lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)
            ).contents
            vkey = int(data.vkCode)
            if vkey in {VK_VOLUME_UP, VK_VOLUME_DOWN}:
                if int(wparam) in {WM_KEYDOWN, WM_SYSKEYDOWN}:
                    direction = "up" if vkey == VK_VOLUME_UP else "down"
                    try:
                        sampled_at, eligible, at_max = self._sample
                        fresh = time.monotonic() - sampled_at <= self.SAMPLE_MAX_AGE
                        if eligible and fresh and self.handler(direction, at_max):
                            self._consumed.add(vkey)
                            return 1
                        # A native key can change Windows volume. Do not use the
                        # pre-key maximum snapshot for a following opposite key.
                        self._sample = (0.0, False, False)
                    except Exception as exc:
                        logger.warning("Volume-key routing failed: %r", exc)
                elif vkey in self._consumed:
                    self._consumed.discard(vkey)
                    return 1
        return user32.CallNextHookEx(self.handle, code, wparam, lparam)

    def close(self) -> None:
        self._stop.set()
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        for worker in (self._thread, self._sampler):
            if worker is not None:
                worker.join(timeout=2.0)
        self._consumed.clear()


def parse_hotkey(spec: str) -> tuple[int, int]:
    parts = [p.strip().upper() for p in spec.split("+") if p.strip()]
    if len(parts) < 2:
        raise ValueError("Hotkey must include at least one modifier and one A-Z/0-9 key.")

    modifier_map = {
        "CTRL": MOD_CONTROL,
        "CONTROL": MOD_CONTROL,
        "ALT": MOD_ALT,
        "SHIFT": MOD_SHIFT,
        "WIN": MOD_WIN,
        "WINDOWS": MOD_WIN,
    }

    key = parts[-1]
    if len(key) != 1 or not key.isalnum() or ord(key) > 0x7F:
        raise ValueError("Hotkey final key must be one ASCII letter A-Z or digit 0-9.")

    modifiers = MOD_NOREPEAT
    for item in parts[:-1]:
        if item not in modifier_map:
            raise ValueError(f"Unsupported hotkey modifier: {item}")
        modifiers |= modifier_map[item]

    return modifiers, ord(key)


def load_config() -> dict:
    config = DEFAULT_CONFIG.copy()
    if not CONFIG_FILE.exists():
        raise FileNotFoundError(f"Missing configuration: {CONFIG_FILE}")

    with CONFIG_FILE.open("r", encoding="utf-8-sig") as f:
        user_config = json.load(f)
    config.update(user_config)
    if "remote_name" not in user_config:
        config["remote_name"] = "QN990F-PC-Controller"

    config["control_method"] = str(config.get("control_method", "lan")).strip().lower()
    if config["control_method"] not in {"lan", "smartthings"}:
        raise ValueError("control_method must be 'lan' or 'smartthings'.")
    config["tv_ip"] = str(config.get("tv_ip", "")).strip()
    if config["control_method"] == "lan" and not config["tv_ip"]:
        raise ValueError("config.json has an empty tv_ip.")

    config["port"] = int(config.get("port", 8002))
    config["idle_minutes"] = float(config.get("idle_minutes", 10))
    config["enable_idle_off"] = bool(config.get("enable_idle_off", config["idle_minutes"] > 0))
    config["respect_display_required"] = bool(config.get("respect_display_required", True))
    config["wake_guard_ms"] = max(0, int(config.get("wake_guard_ms", 800)))
    config["poll_interval_ms"] = max(25, int(config.get("poll_interval_ms", 50)))
    config["socket_timeout_seconds"] = max(1.0, float(config.get("socket_timeout_seconds", 5)))
    config["key_press_delay_seconds"] = max(
        0.0, float(config.get("key_press_delay_seconds", 0.05))
    )
    config["remote_name"] = str(config.get("remote_name", "")).strip()
    if not config["remote_name"]:
        raise ValueError("remote_name cannot be empty.")
    config["connection_refresh_seconds"] = max(
        0.0, float(config.get("connection_refresh_seconds", 8.0))
    )
    config["input_wake_debounce_ms"] = max(
        50, int(config.get("input_wake_debounce_ms", 180))
    )
    config["enable_mouse_move_wake"] = bool(
        config.get("enable_mouse_move_wake", False)
    )
    config["mouse_wake_threshold_counts"] = max(
        0, int(config.get("mouse_wake_threshold_counts", 24))
    )
    config["mouse_motion_window_ms"] = max(
        100, int(config.get("mouse_motion_window_ms", 500))
    )
    config["enable_volume_control"] = bool(config.get("enable_volume_control", True))
    config["tv_volume_floor"] = min(
        100, max(0, int(config.get("tv_volume_floor", 10)))
    )
    config["tv_volume_refresh_seconds"] = max(
        30.0, float(config.get("tv_volume_refresh_seconds", 30.0))
    )

    if config["control_method"] == "smartthings":
        config["smartthings_cli"] = str(config.get("smartthings_cli", "")).strip()
        config["smartthings_cli_script"] = str(
            config.get("smartthings_cli_script", "")
        ).strip()
        config["smartthings_profile"] = str(
            config.get("smartthings_profile", "local.qn990f.picture-controller")
        ).strip()
        config["smartthings_device_id"] = str(
            config.get("smartthings_device_id", "")
        ).strip()
        if not config["smartthings_cli"]:
            raise ValueError("smartthings_cli is empty.")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", config["smartthings_profile"]):
            raise ValueError("smartthings_profile contains unsupported characters.")
        if not re.fullmatch(
            r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
            r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}",
            config["smartthings_device_id"],
        ):
            raise ValueError("smartthings_device_id is not a UUID.")
        config["smartthings_command_timeout_seconds"] = min(
            20.0,
            max(5.0, float(config.get("smartthings_command_timeout_seconds", 20.0))),
        )
        config["smartthings_auth_check_interval_seconds"] = min(
            3600.0,
            max(
                300.0,
                float(config.get("smartthings_auth_check_interval_seconds", 1800.0)),
            ),
        )

    ignored = config.get("ignored_input_device_substrings", [])
    if not isinstance(ignored, list):
        ignored = []
    config["ignored_input_device_substrings"] = [
        str(x).strip().lower() for x in ignored if str(x).strip()
    ]

    parse_hotkey(str(config.get("hotkey", "Ctrl+Alt+P")))
    return config


def write_status(**kwargs) -> None:
    data = {
        "pid": os.getpid(),
        "timestamp": time.time(),
        **kwargs,
    }
    try:
        STATUS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass


def start_status_tray() -> None:
    if not STATUS_TRAY_SCRIPT.is_file():
        logger.warning("Status tray helper is missing: %s", STATUS_TRAY_SCRIPT)
        return
    try:
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-Sta",
                "-ExecutionPolicy", "Bypass",
                "-WindowStyle", "Hidden",
                "-File", str(STATUS_TRAY_SCRIPT),
            ],
            cwd=str(APP_DIR),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
        )
    except Exception as exc:
        logger.warning("Could not start the status tray: %r", exc)


def show_smartthings_auth_prompt() -> None:
    helper = APP_DIR / "Reauthorize-SmartThings.ps1"
    if not helper.is_file():
        logger.error("SmartThings reauthorization helper is missing: %s", helper)
        return
    message = (
        "SmartThings authorization needs renewal. Picture Off commands cannot run "
        "until you sign in again.\n\nReauthorize now?"
    )
    result = user32.MessageBoxW(
        None,
        message,
        "Samsung TV Picture Controller",
        0x00000004 | 0x00000030 | 0x00010000,
    )
    if result != 6:
        return
    try:
        subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(helper),
            ],
            cwd=str(APP_DIR),
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )
    except Exception as exc:
        logger.warning("Could not open SmartThings reauthorization: %r", exc)


# ---------------- Raw Input window ----------------

class RawInputWindow:
    """Hidden Win32 window that receives WM_INPUT and WM_HOTKEY."""

    def __init__(self, config: dict):
        self.config = config
        self.hwnd = None
        self.class_name = f"QN990FRawInput_{os.getpid()}"
        self.hinstance = kernel32.GetModuleHandleW(None)
        self.hotkey_event = threading.Event()
        self.raw_events: queue.SimpleQueue[dict] = queue.SimpleQueue()
        self._device_names: dict[int, str] = {}
        self._wndproc = WNDPROC(self._window_proc)

    def create(self) -> None:
        wc = WNDCLASSW()
        wc.style = 0
        wc.lpfnWndProc = self._wndproc
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = self.hinstance
        wc.hIcon = None
        wc.hCursor = None
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = self.class_name

        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            err = ctypes.get_last_error()
            if err != ERROR_CLASS_ALREADY_EXISTS:
                raise ctypes.WinError(err)

        # Style 0 and never ShowWindow -> hidden top-level window.
        self.hwnd = user32.CreateWindowExW(
            0,
            self.class_name,
            "QN990F Raw Input",
            0,
            0, 0, 0, 0,
            None,
            None,
            self.hinstance,
            None,
        )
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())

        rid_array = (RAWINPUTDEVICE * 2)(
            RAWINPUTDEVICE(
                HID_USAGE_PAGE_GENERIC,
                HID_USAGE_GENERIC_MOUSE,
                RIDEV_INPUTSINK | RIDEV_DEVNOTIFY,
                self.hwnd,
            ),
            RAWINPUTDEVICE(
                HID_USAGE_PAGE_GENERIC,
                HID_USAGE_GENERIC_KEYBOARD,
                RIDEV_INPUTSINK | RIDEV_DEVNOTIFY,
                self.hwnd,
            ),
        )
        if not user32.RegisterRawInputDevices(
            rid_array, 2, ctypes.sizeof(RAWINPUTDEVICE)
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        modifiers, vk = parse_hotkey(str(self.config["hotkey"]))
        if not user32.RegisterHotKey(self.hwnd, HOTKEY_ID, modifiers, vk):
            err = ctypes.get_last_error()
            raise RuntimeError(
                f"Could not register global hotkey {self.config['hotkey']} "
                f"(Win32 error {err}). Another program may already use it."
            )

        logger.info(
            "Raw Input registered for keyboard + mouse; hotkey=%s",
            self.config["hotkey"],
        )

    def close(self) -> None:
        if self.hwnd:
            try:
                user32.UnregisterHotKey(self.hwnd, HOTKEY_ID)
            except Exception:
                pass
            try:
                user32.DestroyWindow(self.hwnd)
            except Exception:
                pass
            self.hwnd = None

    def _device_name(self, hdevice) -> str:
        if not hdevice:
            return "<unknown-device>"

        key = int(ctypes.cast(hdevice, ctypes.c_void_p).value or 0)
        cached = self._device_names.get(key)
        if cached is not None:
            return cached

        size = wintypes.UINT(0)
        result = user32.GetRawInputDeviceInfoW(
            hdevice, RIDI_DEVICENAME, None, ctypes.byref(size)
        )
        if result == 0xFFFFFFFF or size.value == 0:
            name = f"<device:{key:#x}>"
        else:
            buf = ctypes.create_unicode_buffer(size.value + 1)
            cap = wintypes.UINT(len(buf))
            result = user32.GetRawInputDeviceInfoW(
                hdevice,
                RIDI_DEVICENAME,
                ctypes.cast(buf, wintypes.LPVOID),
                ctypes.byref(cap),
            )
            if result == 0xFFFFFFFF:
                name = f"<device:{key:#x}>"
            else:
                name = buf.value or f"<device:{key:#x}>"

        self._device_names[key] = name
        return name

    def _read_raw_input(self, lparam) -> dict | None:
        size = wintypes.UINT(0)
        res = user32.GetRawInputData(
            ctypes.c_void_p(int(lparam)),
            RID_INPUT,
            None,
            ctypes.byref(size),
            ctypes.sizeof(RAWINPUTHEADER),
        )
        if res == 0xFFFFFFFF or size.value == 0:
            return None

        buf = ctypes.create_string_buffer(size.value)
        res = user32.GetRawInputData(
            ctypes.c_void_p(int(lparam)),
            RID_INPUT,
            ctypes.cast(buf, wintypes.LPVOID),
            ctypes.byref(size),
            ctypes.sizeof(RAWINPUTHEADER),
        )
        if res == 0xFFFFFFFF:
            return None

        raw = ctypes.cast(buf, ctypes.POINTER(RAWINPUT)).contents
        device = self._device_name(raw.header.hDevice)

        if raw.header.dwType == RIM_TYPEKEYBOARD:
            kb = raw.data.keyboard
            vkey = int(kb.VKey)
            is_break = bool(int(kb.Flags) & RI_KEY_BREAK)
            return {
                "kind": "keyboard",
                "device": device,
                "vkey": vkey,
                "keydown": not is_break,
                "make_code": int(kb.MakeCode),
                "flags": int(kb.Flags),
                "message": int(kb.Message),
            }

        if raw.header.dwType == RIM_TYPEMOUSE:
            mouse = raw.data.mouse
            button_flags = int(mouse.usButtonFlags)
            dx = int(mouse.lLastX)
            dy = int(mouse.lLastY)

            if button_flags & (RI_MOUSE_WHEEL | RI_MOUSE_HWHEEL):
                return {
                    "kind": "mouse_wheel",
                    "device": device,
                    "button_flags": button_flags,
                    "button_data": int(mouse.usButtonData),
                    "dx": dx,
                    "dy": dy,
                }

            if button_flags & MOUSE_BUTTON_DOWN_MASK:
                return {
                    "kind": "mouse_button",
                    "device": device,
                    "button_flags": button_flags,
                    "dx": dx,
                    "dy": dy,
                }

            if dx != 0 or dy != 0:
                return {
                    "kind": "mouse_move",
                    "device": device,
                    "dx": dx,
                    "dy": dy,
                    "mouse_flags": int(mouse.usFlags),
                }

        return None

    def _window_proc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_HOTKEY and int(wparam) == HOTKEY_ID:
                self.hotkey_event.set()
                return 0

            if msg == WM_INPUT:
                event = self._read_raw_input(lparam)
                if event is not None:
                    self.raw_events.put(event)
                # This is an INPUTSINK window, but DefWindowProc is safe and
                # ensures any system-side raw-input cleanup is performed.
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            if msg == WM_INPUT_DEVICE_CHANGE:
                # Device handles can be reused. Clear names so future logs show
                # the current device identity.
                self._device_names.clear()
                logger.info(
                    "Raw Input device change wParam=%s device=%s",
                    int(wparam),
                    hex(int(lparam)) if lparam else "0x0",
                )
                return 0

            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception as exc:
            logger.exception("WindowProc error: %r", exc)

        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def drain_raw_events(self):
        while True:
            try:
                yield self.raw_events.get_nowait()
            except queue.Empty:
                break


# ---------------- Samsung client ----------------

class TVClient:
    def __init__(self, config: dict):
        self.config = config
        self._tv: SamsungTVWS | None = None
        self._lock = threading.Lock()
        self._last_send_monotonic = 0.0

    def _new_tv(self, pairing: bool = False) -> SamsungTVWS:
        timeout = 45.0 if pairing else float(self.config["socket_timeout_seconds"])
        return SamsungTVWS(
            host=self.config["tv_ip"],
            port=int(self.config["port"]),
            token_file=str(TOKEN_FILE),
            timeout=timeout,
            key_press_delay=float(self.config["key_press_delay_seconds"]),
            name=str(self.config["remote_name"]),
        )

    def pair(self) -> None:
        if not hdmi_target_connected(self.config):
            raise RuntimeError("Pairing requires the bound TV to be active on local HDMI")
        tv = self._new_tv(pairing=True)
        try:
            tv.open()
        finally:
            try:
                tv.close()
            except Exception:
                pass

    def _reset(self) -> None:
        if self._tv is not None:
            try:
                self._tv.close()
            except Exception:
                pass
        self._tv = None
        self._last_send_monotonic = 0.0

    def send(self, key: str, *, plugin_guard=None) -> bool:
        with self._lock:
            if not hdmi_target_connected(self.config):
                logger.info("Blocked TV key %s: bound HDMI display is not active", key)
                self._reset()
                return False
            now = time.monotonic()
            refresh_after = float(self.config.get("connection_refresh_seconds", 8.0))

            if (
                self._tv is not None
                and refresh_after > 0
                and self._last_send_monotonic > 0
                and (now - self._last_send_monotonic) >= refresh_after
            ):
                logger.info(
                    "Discarding idle Samsung WebSocket before %s (idle %.2fs)",
                    key,
                    now - self._last_send_monotonic,
                )
                self._reset()

            for attempt in range(1 if plugin_guard else 2):
                try:
                    if not hdmi_target_connected(self.config):
                        logger.info("TV key %s cancelled after HDMI disconnect", key)
                        self._reset()
                        return False
                    if self._tv is None:
                        logger.info("Opening Samsung WebSocket for %s", key)
                        self._tv = self._new_tv()
                        self._tv.open()
                    if not hdmi_target_connected(self.config):
                        logger.info("TV key %s cancelled after WebSocket setup: HDMI disconnected", key)
                        self._reset()
                        return False
                    if plugin_guard and not plugin_guard():
                        return False
                    self._tv.send_key(
                        key,
                        key_press_delay=float(self.config["key_press_delay_seconds"]),
                    )
                    self._last_send_monotonic = time.monotonic()
                    logger.info("Sent %s", key)
                    return True
                except Exception as exc:
                    logger.warning(
                        "Send %s failed (attempt %d): %r",
                        key,
                        attempt + 1,
                        exc,
                    )
                    self._reset()
                    if attempt == 0:
                        time.sleep(0.12)
            return False

    def get_volume(self):
        # The LAN WebSocket accepts volume keys but has no volume-state query.
        return None

    def close(self) -> None:
        with self._lock:
            self._reset()


class SmartThingsAuthRequired(RuntimeError):
    pass


class SmartThingsCommandRejected(RuntimeError):
    """The service explicitly rejected a command before its effect."""
    pass


def parse_volume_report(attribute):
    """The attribute timestamp describes the report; a GET does not refresh it."""
    if not isinstance(attribute, dict):
        return None
    value = attribute.get("value")
    stamp = attribute.get("timestamp")
    if type(value) is not int or not 0 <= value <= 100 or not isinstance(stamp, str):
        return None
    try:
        reported = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if reported.tzinfo is None:
            return None
        return value, reported.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


class SmartThingsTVClient:
    EXECUTE_CAPABILITY = "execute"
    REMOTE_MARKER_CAPABILITY = "samsungvd.remoteControl"
    AUDIO_VOLUME_CAPABILITY = "audioVolume"
    REMOTE_RESOURCE = "/sec/tv/remotecontrol"

    def _api_request(self, method, path, payload, timeout):
        credentials = json.loads(SMARTTHINGS_CREDENTIALS_FILE.read_text(encoding="utf-8-sig"))
        credential = credentials.get(self._credential_key(), {})
        token = credential.get("accessToken")
        if not isinstance(token, str) or not token:
            raise SmartThingsAuthRequired("Saved SmartThings access token is missing.")
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib_request.Request(
            SMARTTHINGS_API_URL + path,
            data=body,
            headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            method=method,
        )
        if method == "POST" and not hdmi_target_connected(self.config):
            raise RuntimeError("Bound HDMI display is no longer active")
        if method == "POST" and getattr(self, "_plugin_guard", None) and not self._plugin_guard():
            raise RuntimeError("HubDeck gesture is no longer eligible")
        step_guard = getattr(self, "_volume_step_guard", None)
        if method == "POST" and step_guard is not None and not step_guard():
            raise RuntimeError("Volume key batch no longer belongs to the active connection")
        if method == "POST" and any(cmd.get("capability") == "refresh" for cmd in (payload or {}).get("commands", [])):
            guard = getattr(self, "_volume_refresh_guard", None)
            if not guard or not guard():
                raise RuntimeError("Volume refresh is no longer eligible")
        with urllib_request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8")

    @staticmethod
    def _command_receipt(output, command, count=1):
        try:
            results = json.loads(output)["results"]
            if not isinstance(results, list) or len(results) != count:
                raise ValueError("unexpected result count")
            ids, statuses = [], []
            for receipt in results:
                command_id, status = receipt["id"], receipt["status"]
                if not isinstance(command_id, str) or not command_id or command_id in ids:
                    raise ValueError("missing or duplicate command ID")
                if status == "FAILED" and count == 1:
                    raise SmartThingsCommandRejected(f"SmartThings reported FAILED for {command} id={command_id}")
                if status not in {"ACCEPTED", "COMPLETED"}:
                    raise ValueError("batch not fully accepted")
                ids.append(command_id)
                statuses.append(status)
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("SmartThings command receipt was missing or failed.") from exc
        status = "COMPLETED" if all(s == "COMPLETED" for s in statuses) else "ACCEPTED"
        logger.info("SmartThings %s receipt status=%s id=%s; TV panel unverified", command, status, ",".join(ids))
        return status

    def __init__(self, config: dict):
        self.config = config
        self._lock = threading.Lock()
        self._command_times = []
        self._authorization_required = False
        self._authorization_refresh_retry_at = 0.0

    @staticmethod
    def _acquire_process_lock(timeout):
        handle = kernel32.CreateMutexW(
            None, False, "Local\\SamsungTVPictureControllerSmartThings"
        )
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        result = kernel32.WaitForSingleObject(handle, max(1, int(timeout * 1000)))
        if result not in {WAIT_OBJECT_0, WAIT_ABANDONED}:
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            if result == WAIT_TIMEOUT:
                raise RuntimeError("Timed out waiting for another SmartThings operation.")
            raise ctypes.WinError(error)
        return handle

    @staticmethod
    def _is_auth_error(detail):
        detail = detail.lower()
        return any(marker in detail for marker in (
            "enoent",
            "invalid_grant",
            "refresh token",
            "401",
            "authorization requires user interaction",
        ))

    def authorization_required(self):
        return self._authorization_required

    def _credential_key(self):
        return f'{self.config["smartthings_profile"]}:api.smartthings.com'

    @staticmethod
    def _write_credentials(credentials):
        temporary = SMARTTHINGS_CREDENTIALS_FILE.with_name(
            f"{SMARTTHINGS_CREDENTIALS_FILE.name}.{os.getpid()}.tmp"
        )
        try:
            temporary.write_text(
                json.dumps(credentials, indent=4) + "\n", encoding="utf-8"
            )
            os.chmod(temporary, 0o600)
            os.replace(temporary, SMARTTHINGS_CREDENTIALS_FILE)
        finally:
            temporary.unlink(missing_ok=True)

    def _remove_saved_authorization(self):
        if not SMARTTHINGS_CREDENTIALS_FILE.is_file():
            return
        credentials = json.loads(
            SMARTTHINGS_CREDENTIALS_FILE.read_text(encoding="utf-8")
        )
        if credentials.pop(self._credential_key(), None) is not None:
            self._write_credentials(credentials)

    def _refresh_saved_authorization(self, timeout, force=False):
        if not SMARTTHINGS_CREDENTIALS_FILE.is_file():
            return False
        credentials = json.loads(
            SMARTTHINGS_CREDENTIALS_FILE.read_text(encoding="utf-8")
        )
        credential = credentials.get(self._credential_key())
        if not isinstance(credential, dict):
            return False
        try:
            expires = datetime.fromisoformat(
                str(credential["expires"]).replace("Z", "+00:00")
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SmartThingsAuthRequired(
                "The saved SmartThings authorization is invalid."
            ) from exc
        if (
            not force
            and expires > datetime.now(timezone.utc) + SMARTTHINGS_REFRESH_WINDOW
        ):
            return False
        refresh_token = str(credential.get("refreshToken", "")).strip()
        if not refresh_token:
            raise SmartThingsAuthRequired(
                "The saved SmartThings authorization has no refresh token."
            )
        if time.monotonic() < self._authorization_refresh_retry_at:
            raise RuntimeError("SmartThings token refresh retry is pending.")
        body = urllib_parse.urlencode({
            "grant_type": "refresh_token",
            "client_id": SMARTTHINGS_OAUTH_CLIENT_ID,
            "refresh_token": refresh_token,
        }).encode("ascii")
        request = urllib_request.Request(
            SMARTTHINGS_OAUTH_TOKEN_URL,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "@smartthings/cli",
            },
            method="POST",
        )
        try:
            with urllib_request.urlopen(request, timeout=timeout) as response:
                token_data = json.load(response)
        except urllib_error.HTTPError as exc:
            if exc.code in {400, 401}:
                raise SmartThingsAuthRequired(
                    "The SmartThings refresh token was rejected."
                ) from exc
            self._authorization_refresh_retry_at = time.monotonic() + 300.0
            raise RuntimeError(
                f"SmartThings token refresh failed with HTTP {exc.code}."
            ) from exc
        except (urllib_error.URLError, TimeoutError) as exc:
            self._authorization_refresh_retry_at = time.monotonic() + 300.0
            raise RuntimeError(
                "SmartThings token refresh could not reach the authorization service."
            ) from exc
        try:
            lifetime = float(token_data["expires_in"])
            updated = {
                "accessToken": str(token_data["access_token"]),
                "refreshToken": str(token_data["refresh_token"]),
                "expires": (
                    datetime.now(timezone.utc) + timedelta(seconds=lifetime)
                ).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "scope": token_data.get("scope", credential.get("scope")),
                "installedAppId": token_data.get(
                    "installed_app_id", credential.get("installedAppId")
                ),
                "deviceId": token_data.get(
                    "device_id", credential.get("deviceId")
                ),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(
                "SmartThings token refresh returned incomplete credentials."
            ) from exc
        credentials[self._credential_key()] = updated
        self._write_credentials(credentials)
        self._authorization_refresh_retry_at = 0.0
        logger.info("SmartThings authorization refreshed")
        return True

    @staticmethod
    def _result_detail(result):
        detail = "\n".join(
            part for part in (result.stdout, result.stderr) if part
        ).strip()
        return detail[-1200:] if len(detail) > 1200 else detail

    @staticmethod
    def _run_noninteractive(command, environment, timeout):
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = JOBOBJECT_BASIC_LIMIT_INFORMATION()
        limits.LimitFlags = JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        limits.ActiveProcessLimit = 1
        process = None
        try:
            if not kernel32.SetInformationJobObject(
                job,
                JOB_OBJECT_BASIC_LIMIT_INFORMATION_CLASS,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=environment,
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0) | CREATE_SUSPENDED
                ),
            )
            process_handle = wintypes.HANDLE(int(process._handle))
            if not kernel32.AssignProcessToJobObject(job, process_handle):
                raise ctypes.WinError(ctypes.get_last_error())
            resume_status = ntdll.NtResumeProcess(process_handle)
            if resume_status < 0:
                raise OSError(
                    f"NtResumeProcess failed: NTSTATUS "
                    f"0x{resume_status & 0xFFFFFFFF:08X}"
                )
            stdout, stderr = process.communicate(timeout=timeout)
            return subprocess.CompletedProcess(
                command, process.returncode, stdout, stderr
            )
        except Exception:
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate()
            raise
        finally:
            kernel32.CloseHandle(job)

    def _run(self, *args, timeout=None, allow_login=False, force_login=False,
             api_request=None):
        auth_message = (
            "SmartThings authorization requires user interaction; "
            "run Reauthorize SmartThings from the Start menu."
        )
        if self._authorization_required and not allow_login:
            raise SmartThingsAuthRequired(auth_message)
        cli = Path(str(self.config["smartthings_cli"])).expanduser()
        if not cli.is_file():
            raise RuntimeError(f"SmartThings CLI is missing: {cli}")
        command = [str(cli)]
        script_text = str(self.config.get("smartthings_cli_script", "")).strip()
        if script_text:
            script = Path(script_text).expanduser()
            if not script.is_file():
                raise RuntimeError(f"SmartThings CLI script is missing: {script}")
            command.append(str(script))
        command.extend([
            *args,
            "--profile", str(self.config["smartthings_profile"]),
            "--token", "",
            "--language", "NONE",
        ])
        environment = os.environ.copy()
        environment.pop("SMARTTHINGS_TOKEN", None)
        if allow_login:
            environment.pop("BROWSER", None)
        else:
            environment["BROWSER"] = "none"
        command_timeout = (
            float(self.config["smartthings_command_timeout_seconds"])
            if timeout is None else float(timeout)
        )
        process_lock = self._acquire_process_lock(command_timeout)
        try:
            try:
                if force_login:
                    self._remove_saved_authorization()
                else:
                    try:
                        self._refresh_saved_authorization(command_timeout)
                    except SmartThingsAuthRequired as exc:
                        if not allow_login:
                            self._authorization_required = True
                            raise SmartThingsAuthRequired(auth_message) from exc
                        self._remove_saved_authorization()

                if api_request is not None:
                    method, path, payload = api_request
                    try:
                        return self._api_request(method, path, payload, command_timeout)
                    except urllib_error.HTTPError as exc:
                        if exc.code != 401:
                            if 400 <= exc.code < 500:
                                raise SmartThingsCommandRejected(
                                    f"SmartThings API rejected command with HTTP {exc.code}."
                                ) from exc
                            raise RuntimeError(
                                f"SmartThings API returned HTTP {exc.code}."
                            ) from exc
                        try:
                            self._refresh_saved_authorization(command_timeout, force=True)
                        except SmartThingsAuthRequired as refresh_error:
                            self._authorization_required = True
                            raise SmartThingsAuthRequired(auth_message) from refresh_error
                        try:
                            return self._api_request(method, path, payload, command_timeout)
                        except urllib_error.HTTPError as retry_error:
                            if retry_error.code == 401:
                                self._authorization_required = True
                                raise SmartThingsAuthRequired(auth_message) from retry_error
                            if 400 <= retry_error.code < 500:
                                raise SmartThingsCommandRejected(
                                    f"SmartThings API rejected command with HTTP {retry_error.code}."
                                ) from retry_error
                            raise RuntimeError(
                                f"SmartThings API returned HTTP {retry_error.code}."
                            ) from retry_error

                def invoke():
                    if allow_login:
                        return subprocess.run(
                            command,
                            capture_output=True,
                            text=True,
                            env=environment,
                            timeout=command_timeout,
                            check=False,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    return self._run_noninteractive(
                        command, environment, command_timeout
                    )

                result = invoke()
                detail = self._result_detail(result)
                if result.returncode != 0 and self._is_auth_error(detail):
                    try:
                        refreshed = self._refresh_saved_authorization(
                            command_timeout, force=True
                        )
                    except SmartThingsAuthRequired as exc:
                        if not allow_login:
                            self._authorization_required = True
                            raise SmartThingsAuthRequired(auth_message) from exc
                        self._remove_saved_authorization()
                        result = invoke()
                    else:
                        if refreshed:
                            result = invoke()
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    "SmartThings command timed out. Check the network connection."
                ) from exc
            except OSError as exc:
                if getattr(exc, "winerror", None) == 4551:
                    raise RuntimeError(
                        "Windows Application Control blocked the SmartThings runtime. "
                        "Rerun INSTALL-ME.cmd to install the signed Node.js runtime."
                    ) from exc
                raise
        finally:
            kernel32.ReleaseMutex(process_lock)
            kernel32.CloseHandle(process_lock)
        if result.returncode != 0:
            detail = self._result_detail(result)
            if self._is_auth_error(detail):
                self._authorization_required = True
                raise SmartThingsAuthRequired(auth_message)
            raise RuntimeError(detail or f"SmartThings CLI exited with {result.returncode}")
        if allow_login:
            self._authorization_required = False
        return result.stdout

    def check_authorization(self):
        with self._lock:
            if self._authorization_required:
                return False
            try:
                self._run(
                    "devices", str(self.config["smartthings_device_id"]), "--json"
                )
                logger.info("SmartThings authorization check succeeded")
                return True
            except SmartThingsAuthRequired as exc:
                logger.error("SmartThings authorization check failed: %s", exc)
                return False
            except Exception as exc:
                logger.warning("SmartThings authorization check unavailable: %r", exc)
                return None

    def pair(self, force_login=False):
        output = self._run(
            "devices", str(self.config["smartthings_device_id"]), "--json",
            timeout=650,
            allow_login=True,
            force_login=force_login,
        )
        try:
            device = json.loads(output)
        except json.JSONDecodeError as exc:
            raise RuntimeError("SmartThings CLI returned invalid device data.") from exc
        capabilities = set()
        categories = set()
        for component in device.get("components", []):
            if component.get("id") != "main":
                continue
            for capability in component.get("capabilities", []):
                capabilities.add(
                    capability if isinstance(capability, str)
                    else str(capability.get("id", ""))
                )
            for category in component.get("categories", []):
                categories.add(
                    category if isinstance(category, str)
                    else str(category.get("name", ""))
                )
        required = {self.EXECUTE_CAPABILITY, self.REMOTE_MARKER_CAPABILITY}
        if self.config["enable_volume_control"]:
            required.add(self.AUDIO_VOLUME_CAPABILITY)
        if not required.issubset(capabilities) or "Television" not in categories:
            raise RuntimeError(
                "Selected device does not expose the required SmartThings TV controls."
            )
        if device.get("manufacturerName") != "Samsung Electronics" or \
           device.get("type") != "OCF":
            raise RuntimeError("Selected SmartThings device is not a Samsung OCF TV.")
        return str(device.get("label") or device.get("name") or "Samsung TV")

    def _ensure_command_budget(self, needed):
        cutoff = time.monotonic() - 60.0
        self._command_times = [stamp for stamp in self._command_times if stamp > cutoff]
        if len(self._command_times) + needed > 100:
            raise RuntimeError("SmartThings command limit reached; wait one minute.")

    def _send_ocf_remote(self, remote_key):
        payload = {
            "x.com.samsung.tv.keyvalue": remote_key,
            "x.com.samsung.tv.keystatus": "pressAndRelease",
        }
        path = "/devices/{}/commands".format(
            urllib_parse.quote(str(self.config["smartthings_device_id"]), safe="")
        )
        command = {"commands": [{
            "component": "main", "capability": self.EXECUTE_CAPABILITY,
            "command": "execute", "arguments": [self.REMOTE_RESOURCE, payload],
        }]}
        self._command_times.append(time.monotonic())
        output = self._run(api_request=("POST", path, command))
        self._command_receipt(output, remote_key)

    def _send_volume_command(self, remote_key, count=1):
        command = "volumeUp" if remote_key == "KEY_VOLUP" else "volumeDown"
        path = "/devices/{}/commands".format(
            urllib_parse.quote(str(self.config["smartthings_device_id"]), safe="")
        )
        payload = {"commands": [{
            "component": "main", "capability": self.AUDIO_VOLUME_CAPABILITY,
            "command": command, "arguments": [],
        } for _ in range(count)]}
        self._command_times.extend([time.monotonic()] * count)
        output = self._run(api_request=("POST", path, payload))
        self._command_receipt(output, f"audioVolume.{command} x{count}", count)

    def send_volume_steps(self, delta, current):
        """Send a net relative gesture without guessing an absolute TV volume."""
        key = "KEY_VOLUP" if delta > 0 else "KEY_VOLDOWN"
        remaining = min(100, abs(delta))  # The full TV range is 0-100.
        while remaining:
            count = min(remaining, 10)  # SmartThings guards at most ten commands per POST.
            with self._lock:
                if not current() or not hdmi_target_connected(self.config):
                    return False
                self._volume_step_guard = current
                try:
                    self._ensure_command_budget(count)
                    self._send_volume_command(key, count)
                except Exception as exc:
                    # A partial receipt/timeout can mean some steps took effect.
                    # Never replay the POST or send the rest of this gesture.
                    logger.warning("Volume key batch not confirmed; not replaying: %s", exc)
                    return False
                finally:
                    self._volume_step_guard = None
            remaining -= count
        return True

    def send(self, key: str) -> bool:
        with self._lock:
            self.last_send_definitive_failure = False
            if not hdmi_target_connected(self.config):
                logger.info("Blocked SmartThings TV key %s: bound HDMI display is not active", key)
                return False
            try:
                allowed = {
                    str(self.config["picture_off_key"]),
                    str(self.config["wake_key"]),
                    "KEY_VOLUP",
                    "KEY_VOLDOWN",
                }
                if key not in allowed:
                    raise ValueError(f"Unsupported SmartThings action: {key}")
                self._ensure_command_budget(1)
                if key in {"KEY_VOLUP", "KEY_VOLDOWN"}:
                    self._send_volume_command(key)
                else:
                    self._send_ocf_remote(key)
                return True
            except SmartThingsCommandRejected as exc:
                self.last_send_definitive_failure = True
                logger.warning("SmartThings action %s rejected: %s", key, exc)
                return False
            except Exception as exc:
                logger.warning("SmartThings action %s failed: %r", key, exc)
                return False

    def read_cloud_volume(self):
        # The capability-specific GET returns the attribute's original timestamp.
        path = "/devices/{}/components/main/capabilities/audioVolume/status".format(
            urllib_parse.quote(str(self.config["smartthings_device_id"]), safe=""))
        with self._lock:
            try:
                output = self._run(api_request=("GET", path, None), timeout=4)
                return parse_volume_report(json.loads(output).get("volume"))
            except (OSError, ValueError, RuntimeError) as exc:
                logger.warning("SmartThings volume read unavailable: %s", type(exc).__name__)
                return None

    def request_volume_refresh(self, allowed):
        with self._lock:
            if not allowed():
                return False
            self._volume_refresh_guard = allowed
            try:
                device = "/devices/" + urllib_parse.quote(str(self.config["smartthings_device_id"]), safe="")
                if getattr(self, "_volume_can_refresh", None) is None:
                    info = json.loads(self._run(api_request=("GET", device, None), timeout=4))
                    self._volume_can_refresh = any(
                        cap.get("id") == "refresh" for comp in info["components"] if comp["id"] == "main"
                        for cap in comp["capabilities"])
                if not self._volume_can_refresh or not allowed():
                    return False
                self._ensure_command_budget(1)
                path = device + "/commands"
                body = {"commands": [{"component": "main", "capability": "refresh",
                                      "command": "refresh", "arguments": []}]}
                self._command_times.append(time.monotonic())
                result = self._run(api_request=("POST", path, body), timeout=4)
                self._command_receipt(result, "refresh")
                return True
            except (ValueError, OSError, RuntimeError) as exc:
                logger.info("On-demand SmartThings refresh unavailable: %s", type(exc).__name__)
                return False
            finally:
                self._volume_refresh_guard = None

    def get_volume(self):
        with self._lock:
            try:
                output = self._run(
                    "devices:status", str(self.config["smartthings_device_id"]), "--json"
                )
                status = json.loads(output)
                return parse_volume_report(status["components"]["main"]["audioVolume"]["volume"])
            except Exception as exc:
                logger.warning("SmartThings volume query failed: %r", exc)
                return None

    def set_volume(self, value: int) -> bool:
        with self._lock:
            if not hdmi_target_connected(self.config):
                logger.info("Blocked SmartThings TV volume: bound HDMI display is not active")
                return False
            try:
                target = min(100, max(0, int(value)))
                self._ensure_command_budget(1)
                path = "/devices/{}/commands".format(
                    urllib_parse.quote(str(self.config["smartthings_device_id"]), safe="")
                )
                payload = {"commands": [{
                    "component": "main", "capability": self.AUDIO_VOLUME_CAPABILITY,
                    "command": "setVolume", "arguments": [target],
                }]}
                self._command_times.append(time.monotonic())
                output = self._run(api_request=("POST", path, payload))
                self._command_receipt(output, f"audioVolume.setVolume({target})")
                return True
            except Exception as exc:
                logger.warning("SmartThings set volume failed: %r", exc)
                return False

    def close(self) -> None:
        pass


def make_tv_client(config: dict):
    if config["control_method"] == "smartthings":
        return SmartThingsTVClient(config)
    return TVClient(config)


class VolumeCoordinator:
    BUFFER_SECONDS = 0.35  # A quick manual tap sequence can have 200-300 ms gaps.
    MAX_KEY_BATCH_SECONDS = 1.0
    SLIDER_BUFFER_SECONDS = 0.2
    MAX_REPORT_AGE = 120.0
    FEEDBACK_SETTLE = 0.5
    FEEDBACK_MIN_INTERVAL = 15.0

    def __init__(self, config: dict, tv, menu_dir=None, *, reader=None, event_logger=None):
        self._reader = reader
        self._read_source = ""
        self._last_accepted_volume = None
        self.config = config
        self._logger = logger if event_logger is None else event_logger
        self.tv = tv
        self._lock = threading.Lock()
        self._baseline_ready = threading.Condition(self._lock)
        self._key_wait_until = 0.0
        self._stop = threading.Event()
        self._commands = queue.SimpleQueue()
        self._connection_epoch = 0
        self._tv_volume = None
        # Do not use a previous session's estimate as a new keypress baseline.
        self._volume_as_of = time.time()
        self._volume_write_generation = 0
        self._dial_estimate = None
        self._dial_fence = 0.0
        self._dial_steps = []
        self._volume_is_local = False
        self._inflight = None
        self._relative_delta = None
        self._feedback_due = self._feedback_not_before = 0.0
        self._feedback_state = ""
        self._estimate_valid_until = 0.0
        self._buffer_start_volume = None
        self._buffer_deadline = 0.0
        self._key_batch_limit = 0.0
        self._menu_dir = menu_dir
        self._menu_hdmi_connected = hdmi_target_connected(config)
        self._menu_session = uuid.uuid4().hex
        self._menu_request_id = ""
        self._menu_completed_id = ""
        self._menu_error = ""
        self._menu_last_status = None
        self._worker = threading.Thread(
            target=self._run, daemon=True, name="QN990F-VolumeControl"
        )
        self._worker.start()
        self._read_thread = None
        if self._reader is not None:
            self._read_thread = threading.Thread(target=self._read_loop, daemon=True, name="TV-VolumeReadback")
            self._read_thread.start()

    def _publish_menu_status(self):
        if self._menu_dir is None:
            return
        supported = callable(getattr(self.tv, "set_volume", None))
        auth_required = getattr(self.tv, "authorization_required", lambda: False)()
        with self._lock:
            absolute_pending = self._relative_delta is None and bool(self._buffer_deadline or self._inflight == "absolute")
            last_report = (self._tv_volume is not None and not self._volume_is_local
                           and not 0 <= time.time() - self._volume_as_of <= self.MAX_REPORT_AGE)
            available = supported and self._menu_hdmi_connected and not auth_required and not self._stop.is_set()
            if self._stop.is_set():
                state, message = "stopped", "Controller is stopped."
            elif not self._menu_hdmi_connected:
                state, message = "hdmi_disconnected", "Bound TV is not connected by HDMI; TV volume control is inactive."
            elif not supported:
                state, message = "unavailable", "Exact TV volume requires SmartThings."
                if self._tv_volume is not None and self._read_source:
                    message = f"Read via {self._read_source}. " + message
            elif auth_required:
                state, message = "authorization_required", "Reauthorize SmartThings to control TV volume."
            elif self._menu_error:
                state, message = "error", self._menu_error
            elif self._menu_request_id != self._menu_completed_id or absolute_pending:
                state, message = "pending", "Setting TV volume..."
            elif self._relative_delta is not None or self._inflight == "relative":
                state, message = "pending", "Adjusting TV volume..."
            elif self._tv_volume is None and self._feedback_state:
                state = "ready"
                message = {"waiting": "Volume adjustment sent; checking the TV's level...",
                           "baseline": "Checking TV volume for keyboard control...",
                           "unconfirmed": "TV has not reported its current volume."}[self._feedback_state]
            elif self._tv_volume is None:
                state, message = "ready", "No recent TV volume report. Choose a level with the slider."
            elif self._volume_is_local:
                state, message = "ready", "Last set here; TV volume not independently confirmed."
            elif last_report:
                state, message = "ready", f"Last reported via {self._read_source}; current TV level unconfirmed."
            else:
                state, message = "ready", (f"Read via {self._read_source}." if self._read_source else "")
            estimate = self._display_estimate() if available and state == "ready" and self._tv_volume is None else None
            matched = (estimate is not None and
                       getattr(self._reader, "matches_round_trip", lambda *_: False)(
                           estimate, self._dial_steps, self._dial_fence) is True)
            if matched:
                message = "SmartThings matches the net adjustment; report time unchanged."
            elif estimate:
                age = int((time.time() - estimate[1]) // 60)
                message = f"Estimated; last report {age} min ago. TV level unconfirmed."
            payload = {
                "session": self._menu_session,
                "pid": os.getpid(),
                "available": available,
                "state": state,
                "message": message,
                "value": estimate[0] if matched else self._tv_volume,
                "generation": self._volume_write_generation,
                "dial_estimate": estimate,
                "display_estimate": estimate[0] if estimate and not matched else None,
                "source": ("pending" if absolute_pending else "last_set" if self._volume_is_local else "last_report" if last_report
                           else self._read_source) if self._tv_volume is not None else ("matched" if matched else "unknown"),
                "request_id": self._menu_completed_id,
            }
            if payload == self._menu_last_status:
                return
            path = self._menu_dir / "volume-status.json"
            temporary = path.with_suffix(".tmp")
            try:
                temporary.write_text(json.dumps(payload), encoding="utf-8")
                os.replace(temporary, path)
                self._menu_last_status = payload
            except OSError as exc:
                self._logger.warning("Could not publish menu volume status: %s", exc)

    def _poll_menu_request(self):
        if self._menu_dir is None:
            return
        try:
            request = json.loads(
                (self._menu_dir / "volume-request.json").read_text(encoding="utf-8-sig")
            )
        except (OSError, ValueError):
            return
        if not isinstance(request, dict):
            return
        request_id = request.get("id")
        if not isinstance(request_id, str) or not request_id:
            return
        with self._lock:
            if request.get("session") != self._menu_session or request_id == self._menu_request_id:
                return
            self._menu_request_id = request_id
            epoch = self._connection_epoch
        target = request.get("value")
        created = request.get("created_at")
        error = ""
        if type(target) is not int or not 0 <= target <= 100:
            error = "TV volume must be an integer from 0 to 100."
        elif not isinstance(created, (int, float)) or not 0 <= time.time() - created <= 60:
            error = "Volume request expired; move the slider again."
        elif not callable(getattr(self.tv, "set_volume", None)):
            error = "Exact TV volume requires SmartThings."
        elif getattr(self.tv, "authorization_required", lambda: False)():
            error = "Reauthorize SmartThings to control TV volume."
        elif not hdmi_target_connected(self.config):
            self.disconnected()
            return
        with self._lock:
            if epoch != self._connection_epoch or request.get("session") != self._menu_session:
                return
            if not self._menu_hdmi_connected:
                self._menu_completed_id = request_id
                return
            self._menu_error = error
            if error:
                self._menu_completed_id = request_id
                return
            # Absolute menu targets share the media-key buffer and its worker.
            # A new target replaces earlier unsent steps, including targets below 10.
            notify = self._buffer_deadline == 0.0
            self._relative_delta = None  # Explicit slider target supersedes any unsent steps.
            self._buffer_start_volume = None
            self._tv_volume = target
            now = time.monotonic()
            self._key_batch_limit = 0.0
            self._buffer_deadline = now + self.SLIDER_BUFFER_SECONDS
            self._estimate_valid_until = now + 2 * float(self.config["tv_volume_refresh_seconds"])
        if notify:
            self._commands.put(("flush_volume", epoch))

    def handle_key(self, direction: str, system_is_max=False, *, check_hdmi=True,
                   wait_for_baseline=False) -> bool:
        if check_hdmi and not hdmi_target_connected(self.config):
            self.disconnected()
            return False
        if getattr(self.tv, "authorization_required", lambda: False)():
            return False
        if direction == "up":
            if not system_is_max:
                return False
            with self._lock:
                if not self._has_key_baseline():
                    self._queue_relative_locked(1)
                    return True
                if self._tv_volume >= 100:
                    return True
                notify = self._buffer_deadline == 0.0
                if notify:
                    self._buffer_start_volume = self._tv_volume
                self._tv_volume += 1
                now = time.monotonic()
                self._extend_key_batch_locked(now)
                self._estimate_valid_until = now + max(
                    5.0, float(self.config["tv_volume_refresh_seconds"]) * 2
                )
                epoch = self._connection_epoch
            if notify:
                self._commands.put(("flush_volume", epoch))
            return True

        floor = int(self.config["tv_volume_floor"])
        with self._lock:
            if (wait_for_baseline and floor > 0 and not self._has_key_baseline()
                    and not self._buffer_deadline and self._inflight is None
                    and self._reader is not None and self._menu_hdmi_connected
                    and callable(getattr(self.tv, "set_volume", None))
                    and time.monotonic() >= self._key_wait_until):
                # Only the dedicated global-hotkey worker may wait for a sample.
                # Route the original key normally at the floor or on timeout.
                now = time.monotonic()
                epoch = self._connection_epoch
                self._key_wait_until = now + 2.0
                self._feedback_due = now
                self._feedback_state = "baseline"
                self._baseline_ready.wait_for(
                    lambda: self._has_key_baseline() or not self._menu_hdmi_connected
                    or epoch != self._connection_epoch or self._stop.is_set(), timeout=0.8)
                if (epoch != self._connection_epoch or not self._menu_hdmi_connected
                        or self._stop.is_set()):
                    return False
            if not self._has_key_baseline():
                # An opposite step can cancel an unsent increase without taking
                # an unknown TV below its floor. Other decreases stay native.
                if (self._relative_delta or 0) > 0 or floor == 0:
                    self._queue_relative_locked(-1)
                    return True
                # Pass this key to Windows, but obtain a safe baseline for the
                # next press instead of requiring the user to open the tray.
                if (self._reader is not None and self._menu_hdmi_connected
                        and callable(getattr(self.tv, "set_volume", None))
                        and self._feedback_state not in {"waiting", "baseline"}):
                    self._feedback_due = time.monotonic() + self.FEEDBACK_SETTLE
                    self._feedback_state = "baseline"
                return False
            if self._tv_volume <= floor:
                return False
            notify = self._buffer_deadline == 0.0
            if notify:
                self._buffer_start_volume = self._tv_volume
            self._tv_volume -= 1
            now = time.monotonic()
            self._extend_key_batch_locked(now)
            self._estimate_valid_until = now + max(
                5.0, float(self.config["tv_volume_refresh_seconds"]) * 2
            )
            epoch = self._connection_epoch
        if notify:
            self._commands.put(("flush_volume", epoch))
        return True

    def disconnected(self) -> None:
        with self._lock:
            self._menu_hdmi_connected = False
            self._dial_estimate = None
            self._dial_fence = time.time()
            self._dial_steps.clear()
            self._connection_epoch += 1
            self._tv_volume = None
            self._volume_as_of = max(time.time(), self._volume_as_of)
            self._volume_is_local = False
            self._inflight = self._relative_delta = None
            self._feedback_state = ""
            self._feedback_due = 0.0
            self._key_wait_until = 0.0
            self._last_accepted_volume = None
            self._buffer_deadline = 0.0
            self._buffer_start_volume = None
            self._estimate_valid_until = 0.0
            self._menu_completed_id = self._menu_request_id
            self._baseline_ready.notify_all()
        self._publish_menu_status()

    def on_hdmi_connected(self) -> None:
        with self._lock:
            if self._menu_hdmi_connected:
                return
            self._menu_hdmi_connected = True
            # An old slider release (or read request) must not cross a reconnect.
            self._menu_session = uuid.uuid4().hex
            self._menu_request_id = self._menu_completed_id = ""
            self._volume_as_of = max(self._volume_as_of, time.time())
        self._publish_menu_status()

    def _extend_key_batch_locked(self, now):
        if not self._buffer_deadline or not self._key_batch_limit:
            self._key_batch_limit = now + self.MAX_KEY_BATCH_SECONDS
        self._buffer_deadline = min(now + self.BUFFER_SECONDS, self._key_batch_limit)

    def _display_estimate(self):
        # A cloud GET may arrive several batches late. Apply only receipts
        # newer than the sample, in order (clamping matters at 0 and 100).
        sample = getattr(self._reader, "last_cloud_sample", None)
        base = self._dial_estimate
        now = time.time()
        if (isinstance(sample, tuple) and self._dial_fence < sample[1] <= now
                and (not base or sample[1] > base[1])):
            level, stamp = sample
            for completed, delta in self._dial_steps:
                if completed > stamp:
                    level = max(0, min(100, level + delta))
            base = self._dial_estimate = (level, stamp)
        if base and 0 <= now - base[1] < 1860:
            return base
        return None

    def _update_dial_estimate(self, success, steps, target, verified):
        # Never use display estimates as a key baseline or an absolute target.
        now = time.time()
        if not success or verified is not None or steps is None:
            self._dial_steps.clear()
            self._dial_fence = now
            self._dial_estimate = (verified if verified is not None else target, now) if success else None
            return
        base = self._display_estimate()
        self._dial_steps.append((now, steps))
        if len(self._dial_steps) > 64:
            self._dial_fence = self._dial_steps.pop(0)[0]
        if base:
            self._dial_estimate = (max(0, min(100, base[0] + steps)), base[1])

    def plugin_steps(self, steps):
        """Queue relative TV steps and return a marker for their readback."""
        with self._lock:
            if (self._stop.is_set() or not self._menu_hdmi_connected or self._inflight == "absolute"
                    or (self._buffer_deadline and self._relative_delta is None)):
                return None
            self._queue_relative_locked(steps)
            return self._connection_epoch, self._volume_write_generation + int(self._inflight == "relative")

    def plugin_level_after(self, marker, timeout=1.2):
        """Wait briefly for the existing readback path to confirm the level."""
        epoch, generation = marker

        def confirmed():
            return (self._volume_write_generation > generation and not self._buffer_deadline
                    and not self._inflight and not self._volume_is_local
                    and type(self._tv_volume) is int and 0 <= self._tv_volume <= 100)

        with self._baseline_ready:
            self._baseline_ready.wait_for(
                lambda: epoch != self._connection_epoch or self._stop.is_set() or confirmed(),
                timeout=timeout,
            )
            if epoch == self._connection_epoch and not self._stop.is_set() and confirmed():
                return self._tv_volume
            return None

    def _queue_relative_locked(self, step):
        notify = self._buffer_deadline == 0.0
        self._relative_delta = (self._relative_delta or 0) + step
        self._extend_key_batch_locked(time.monotonic())
        if notify:
            self._commands.put(("flush_volume", self._connection_epoch))

    def _flush_volume_buffer(self, epoch: int) -> None:
        while not self._stop.is_set():
            with self._lock:
                if epoch != self._connection_epoch:
                    return
            if not hdmi_target_connected(self.config):
                self.disconnected()
                return
            self._poll_menu_request()
            self._publish_menu_status()
            with self._lock:
                if epoch != self._connection_epoch or not self._buffer_deadline:
                    return
                remaining = self._buffer_deadline - time.monotonic()
                if remaining <= 0:
                    target, start = self._tv_volume, self._buffer_start_volume
                    steps = self._relative_delta
                    self._relative_delta = self._buffer_start_volume = None
                    self._buffer_deadline = 0.0
                    self._key_batch_limit = 0.0
                    request_id = self._menu_request_id
                    if steps == 0 or (steps is None and (target is None or target == start)):
                        self._menu_completed_id = request_id
                        return
                    self._inflight = "absolute" if steps is None else "relative"
            if remaining > 0:
                self._stop.wait(remaining)
                continue

            def current():
                if steps is not None:
                    self._poll_menu_request()  # A slider may supersede remaining chunks during I/O.
                with self._lock:
                    return (not self._stop.is_set() and self._menu_hdmi_connected and epoch == self._connection_epoch
                            and not (steps is not None and self._buffer_deadline and self._relative_delta is None))

            verified_level = None
            try:
                if getattr(self.tv, "ip_mixer", False) is True:
                    success, verified_level = self.tv.commit(
                        target, start, steps, current, floor=int(self.config["tv_volume_floor"]))
                elif steps is None:
                    success = current() and self.tv.set_volume(target)
                elif callable(getattr(self.tv, "send_volume_steps", None)):
                    success = self.tv.send_volume_steps(steps, current)
                else:
                    # LAN remotes expose only individual keys. Still cancel opposing
                    # steps locally and stop on disconnect, failure or a new slider target.
                    key = "KEY_VOLUP" if steps > 0 else "KEY_VOLDOWN"
                    success = all(current() and self.tv.send(key) for _ in range(min(100, abs(steps))))
            except Exception as exc:
                self._logger.warning("Volume write outcome unknown; not replaying: %s", exc)
                success = False
            with self._lock:
                if epoch != self._connection_epoch:
                    return
                self._inflight = None
                self._volume_as_of = max(time.time(), self._volume_as_of)
                self._volume_write_generation += 1
                self._update_dial_estimate(success, steps, target, verified_level)
                self._volume_is_local = bool(success and steps is None)
                self._last_accepted_volume = (target, self._volume_as_of) if self._volume_is_local else None
                if request_id == self._menu_request_id:
                    self._menu_completed_id = request_id
                    self._menu_error = "" if success else "TV volume change failed or was not confirmed; check the controller log."
                if not self._volume_is_local and not (self._buffer_deadline and self._relative_delta is None):
                    self._tv_volume = None
                    self._estimate_valid_until = 0.0
                # A receipt does not report a numeric level. Coalesce readbacks
                # for successive writes on the separate reader, never replay a write.
                if verified_level is not None and not self._buffer_deadline:
                    self._tv_volume = verified_level
                    self._read_source = "IP Remote"
                    self._estimate_valid_until = self._feedback_due = 0.0
                    self._feedback_state = ""
                    self._volume_is_local = False
                    self._last_accepted_volume = None
                    self._logger.info("IP Remote confirmed TV volume: %d", verified_level)
                elif self._reader is not None:
                    self._feedback_due = time.monotonic() + self.FEEDBACK_SETTLE
                    self._feedback_state = "waiting"
                self._baseline_ready.notify_all()
            self._publish_menu_status()
            return

    def _process_command(self, command: str, epoch: int) -> None:
        if command == "flush_volume":
            self._flush_volume_buffer(epoch)

    def _has_key_baseline(self):
        # A pending relative gesture never inherits a stale absolute estimate.
        return (self._relative_delta is None and callable(getattr(self.tv, "set_volume", None))
                and self._tv_volume is not None and (
                    self._buffer_deadline > 0 or self._inflight == "absolute" or (
                        self._inflight is None and 0 <= time.time() - self._volume_as_of <= self.MAX_REPORT_AGE
                    )
                ))

    def _read_loop(self):
        from volume_readback import menu_read_requested
        interval = float(self.config["tv_volume_refresh_seconds"])
        next_poll = next_demand = retry_sync_at = 0.0
        synced_session = None
        seen = None
        while not self._stop.is_set():
            demand, seen = menu_read_requested(self._menu_dir, self._menu_session, seen)
            now = time.monotonic()
            demand = demand and now >= next_demand
            with self._lock:
                ticket = None
                session = self._menu_session
                connected = self._menu_hdmi_connected
                busy = self._inflight or self._buffer_deadline
                if (not busy and self._feedback_due and now >= self._feedback_due
                        and (self._feedback_state == "baseline" or now >= self._feedback_not_before)):
                    ticket = (self._connection_epoch, self._volume_write_generation)
                    self._feedback_due = 0.0
                feedback_queued = bool(self._feedback_due)
            # The session rotates only on a verified reconnect; the monitor's
            # repeated positive samples must not each send a device refresh.
            last_refresh = getattr(self._reader, "last_cloud_refresh", float("-inf"))
            sync = None
            if connected and now >= retry_sync_at:
                if session != synced_session:
                    sync = "connect"
                elif now >= max(next_poll, last_refresh + interval):
                    sync = "periodic"
            if ticket is not None or (not busy and not feedback_queued and (demand or sync)):
                if demand:
                    next_demand = now + 5
                confirmed = False
                try:
                    confirmed = self._refresh_volume(demand or ticket is not None, ticket=ticket,
                                                     sync=(session, sync) if sync else None)
                except Exception as exc:
                    self._logger.warning("Volume readback failed: %s", type(exc).__name__)
                if ticket is not None:
                    with self._lock:
                        self._feedback_not_before = time.monotonic() + self.FEEDBACK_MIN_INTERVAL
                        if ticket == (self._connection_epoch, self._volume_write_generation):
                            if not confirmed and (self._inflight or self._buffer_deadline):
                                self._feedback_due = time.monotonic() + self.FEEDBACK_SETTLE
                            else:
                                self._feedback_state = "" if confirmed else "unconfirmed"
                    self._publish_menu_status()
                if sync:
                    finished = time.monotonic()
                    retry_sync_at = finished + 2.0  # Keep the latest attach pending across brief flaps.
                    if confirmed is not None:
                        # A failed/stale GET also counts as an attempt. A skipped
                        # or superseded cycle (None) stays due until it's eligible.
                        synced_session = session
                        next_poll = finished + interval
                        self._publish_menu_status()
            self._stop.wait(0.2)

    def _refresh_volume(self, demand=False, *, ticket=None, sync=None):
        with self._lock:
            if not self._menu_hdmi_connected or (sync and sync[0] != self._menu_session):
                return
            if self._inflight or self._buffer_deadline or (not (demand or sync) and time.monotonic() < self._estimate_valid_until):
                return
            epoch = self._connection_epoch
            fence = self._volume_as_of
            write_generation = self._volume_write_generation
            if ticket is not None and ticket != (epoch, write_generation):
                return
            known = None if self._volume_is_local else (self._tv_volume, fence)
            last_set = self._last_accepted_volume
            after_write = ticket is not None and time.monotonic() >= self._feedback_not_before
        if self._reader is None:
            report = self.tv.get_volume()
            source = "SmartThings"
        else:
            if not self._reader.allowed():
                return
            def still_current():
                with self._lock:
                    return (not self._stop.is_set() and epoch == self._connection_epoch and fence == self._volume_as_of
                            and write_generation == self._volume_write_generation
                            and not self._inflight and not self._buffer_deadline)
            sample = self._reader.read(fence, demand, known=known, last_set=last_set, valid=still_current,
                                       after_write=after_write, sync_remote=sync is not None,
                                       prefer_direct=bool(sync and sync[1] == "periodic"))
            if self._stop.is_set() or not self._reader.allowed():
                return
            report, source = (sample[:2], sample[2]) if sample else (None, "")
        with self._lock:
            now = time.time()
            if (epoch != self._connection_epoch or self._inflight or self._buffer_deadline
                    or self._volume_write_generation != write_generation or self._volume_as_of != fence):
                return
            if (not sync and ticket is None and time.monotonic() < self._estimate_valid_until
                    and (not demand or not report or report[0] != self._tv_volume)):
                return
            if report is None:
                cached = getattr(self._reader, "last_cloud_sample", None)
                if (sync or ticket) and isinstance(cached, tuple):
                    self._logger.info("Volume sync (%s): no fresh reading; last SmartThings level=%d age=%.0fs",
                                sync[1] if sync else "adjustment", cached[0], now - cached[1])
                elif sync and sync[1] == "connect":
                    self._logger.info("HDMI connection volume sync: no fresh report yet")
                return False
            value, reported_at = report
            # A local read may start on the same clock tick as a write receipt;
            # the generation check above handles concurrency. Cloud events must be newer.
            fresh = reported_at >= fence if source in {"HDMI DDC", "LAN UPnP", "IP Remote"} else reported_at > fence
            if fresh and reported_at <= now and now - reported_at <= self.MAX_REPORT_AGE:
                self._tv_volume = value
                self._dial_estimate = (value, reported_at)
                self._volume_as_of = reported_at
                self._volume_is_local = False
                self._read_source = source
                self._feedback_state = ""
                self._estimate_valid_until = 0.0
                self._baseline_ready.notify_all()
                if ticket is not None:
                    self._logger.info("Keyboard/slider volume feedback: level=%d source=%s", value, source)
                if sync:
                    self._logger.info("Volume sync (%s): level=%d source=%s", sync[1], value, source)
                return True
            return False

    def _run(self) -> None:
        refresh_at = 0.0
        while not self._stop.is_set():
            self._poll_menu_request()
            self._publish_menu_status()
            if getattr(self.tv, "authorization_required", lambda: False)():
                return
            now = time.monotonic()
            if self._reader is None and now >= refresh_at:
                self._refresh_volume()
                if getattr(self.tv, "authorization_required", lambda: False)():
                    self._publish_menu_status()
                    return
                refresh_at = time.monotonic() + float(
                    self.config["tv_volume_refresh_seconds"]
                )
                self._publish_menu_status()
            if self._stop.is_set():
                break
            try:
                command, epoch = self._commands.get(timeout=0.1)
            except queue.Empty:
                continue
            self._process_command(command, epoch)

    def stop(self) -> None:
        self._stop.set()
        timeout = float(
            self.config.get("smartthings_command_timeout_seconds", 0.0)
        ) + 1.0
        self._worker.join(timeout=max(1.0, timeout))
        if self._read_thread is not None:
            self._read_thread.join(timeout=7)
        self._publish_menu_status()


# ---------------- Controller state machine ----------------

class Controller:
    def __init__(self, config: dict, *, volume_menu=False, resume_picture_off=False,
                 tv_client=None):
        self.config = config
        self._logger = controller_logger(config)
        self.tv = make_tv_client(config) if tv_client is None else tv_client
        self.volume = None
        self._operation_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._input_lock = threading.Lock()
        self._stop = threading.Event()
        self._auth_notice_sent = False
        self._auth_thread = None

        self.picture_off = resume_picture_off and hdmi_target_connected(config)
        self._hdmi_next_check = 0.0
        self._hdmi_last_connected = None
        self.wake_not_before = 0.0
        self.next_off_attempt = 0.0
        self.next_wake_attempt = 0.0
        self.off_retry_at = 0.0
        self.off_retry_count = 0
        self.off_retry_token = 0

        self.hotkey_input_suppress_until = 0.0
        self.pending_input_wake_at = 0.0
        self.pending_input_source = ""
        self.pending_input_device = ""

        # device -> (last_motion_time, accumulated |dx|+|dy|)
        self.mouse_motion: dict[str, tuple[float, int]] = {}

        self._display_required_cache = False
        self._display_required_checked_at = 0.0
        reader = None
        self.ip_remote = None
        volume_client = self.tv
        if volume_menu and (APP_DIR / "ip-remote.json").is_file():
            try:
                from samsung_ip_remote import configured, VolumeAdapter
                def remote_allowed():
                    return not self._stop.is_set() and not self.is_picture_off() and hdmi_target_connected(config)
                self.ip_remote = configured(APP_DIR, config, remote_allowed, logger)
                if self.ip_remote:
                    volume_client = VolumeAdapter(self.tv, self.ip_remote, logger)
            except (ImportError, ValueError, OSError) as exc:
                self._logger.warning("IP Remote unavailable (%s); using existing client", type(exc).__name__)
        if volume_menu:
            from volume_readback import VolumeReadback, helper_number
            child = [sys.executable, "-B", str(Path(__file__).resolve())]
            def allowed():
                return (not self._stop.is_set() and not self._operation_lock.locked()
                        and not self.is_picture_off() and hdmi_target_connected(config))
            lan = config.get("volume_upnp_ip") or config.get("tv_ip")
            reader = VolumeReadback(
                (lambda: helper_number(child + ["--read-ddc-volume"], 6)) if config.get("volume_ddc", True) else None,
                (lambda: helper_number(child + ["--read-upnp-volume"], 6)) if lan and config.get("volume_upnp_udn") else None,
                getattr(self.tv, "read_cloud_volume", None), getattr(self.tv, "request_volume_refresh", None),
                allowed, self._stop, logger,
                ip_remote=self.ip_remote,
            )
        self.volume = (
            VolumeCoordinator(config, volume_client, APP_DIR if volume_menu else None, reader=reader)
            if config["enable_volume_control"] or volume_menu else None
        )

    def _write_status(self, **state) -> None:
        if self.config.get("_self_test_hdmi") is not _SELF_TEST_HDMI_SENTINEL:
            write_status(**state)

    def start_authorization_monitor(self) -> None:
        if self.config["control_method"] != "smartthings":
            return
        self._auth_thread = threading.Thread(
            target=self._authorization_monitor,
            daemon=True,
            name="QN990F-SmartThingsAuth",
        )
        self._auth_thread.start()

    def _report_authorization_required(self) -> None:
        with self._state_lock:
            if self._auth_notice_sent:
                return
            self._auth_notice_sent = True
        self._logger.error("SmartThings authorization requires interactive sign-in")
        self._write_status(
            running=True,
            state="authorization_required",
            last_action="smartthings_auth_failed",
            reason="reauthorization_required",
        )
        threading.Thread(
            target=show_smartthings_auth_prompt,
            daemon=True,
            name="QN990F-SmartThingsAuthPrompt",
        ).start()

    def _authorization_monitor(self) -> None:
        if self._stop.wait(5.0):
            return
        interval = float(self.config["smartthings_auth_check_interval_seconds"])
        check_at = 0.0
        while not self._stop.is_set():
            if self.tv.authorization_required():
                self._report_authorization_required()
                return
            now = time.monotonic()
            if now >= check_at:
                result = self.tv.check_authorization()
                if result is False:
                    self._report_authorization_required()
                    return
                check_at = now + (
                    interval if result is True else min(interval, 300.0)
                )
            if self._stop.wait(min(1.0, max(0.0, check_at - time.monotonic()))):
                return

    def _report_auth_after_failure(self) -> bool:
        if not hdmi_target_connected(self.config):
            return False
        if self.config["control_method"] == "smartthings" and \
           getattr(self.tv, "authorization_required", lambda: False)():
            self._report_authorization_required()
            return True
        return False

    def handle_volume_key(self, direction: str, system_is_max=False, *, check_hdmi=True,
                          wait_for_baseline=False) -> bool:
        if self.volume is None or not self.config["enable_volume_control"]:
            return False
        return self.volume.handle_key(direction, system_is_max, check_hdmi=check_hdmi,
                                      wait_for_baseline=wait_for_baseline)

    def _set_picture_off_state(self, off: bool) -> None:
        with self._state_lock:
            self.picture_off = off

    def is_picture_off(self) -> bool:
        with self._state_lock:
            return self.picture_off

    def _clear_pending_wake(self) -> None:
        with self._input_lock:
            self.pending_input_wake_at = 0.0
            self.pending_input_source = ""
            self.pending_input_device = ""
            self.mouse_motion.clear()

    def blank(self, reason: str, force: bool = False,
              retry_token: int | None = None) -> bool:
        with self._operation_lock:
            if retry_token is not None:
                with self._state_lock:
                    if (retry_token != self.off_retry_token or
                            self.off_retry_at <= 0.0 or
                            time.monotonic() < self.off_retry_at):
                        return False
                    self.off_retry_at = 0.0
            if self.is_picture_off() and not force:
                return True

            ok = self.tv.send(str(self.config["picture_off_key"]))
            if not ok:
                if not hdmi_target_connected(self.config):
                    self._set_picture_off_state(False)
                    self._clear_pending_wake()
                    self._write_status(running=True, state="hdmi_disconnected",
                                 hdmi_connected=False, last_action="blank_blocked")
                    return False
                self.next_off_attempt = (
                    float("inf") if self.config["control_method"] == "smartthings"
                    else time.monotonic() + 5.0
                )
                retry_pending = False
                if reason in {"hotkey", "hotkey_retry"} and \
                   getattr(self.tv, "last_send_definitive_failure", False):
                    with self._state_lock:
                        if self.off_retry_count < 3:
                            self.off_retry_at = time.monotonic() + (5, 15, 30)[self.off_retry_count]
                            self.off_retry_count += 1
                            retry_pending = True
                else:
                    with self._state_lock:
                        self.off_retry_at = 0.0
                if not self._report_auth_after_failure():
                    self._write_status(
                        running=True,
                        state="error",
                        last_action="blank_failed",
                        reason=reason,
                        picture_confirmation=("rejected" if getattr(
                            self.tv, "last_send_definitive_failure", False
                        ) else "unknown"),
                        off_retry_pending=retry_pending,
                    )
                return False

            now = time.monotonic()
            self.wake_not_before = now + (
                int(self.config["wake_guard_ms"]) / 1000.0
            )
            self._clear_pending_wake()
            self._set_picture_off_state(True)
            with self._state_lock:
                self.off_retry_at = 0.0

            self._logger.info("Picture Off request accepted (%s); physical panel unverified", reason)
            self._write_status(
                running=True,
                state="picture_off",
                hdmi_connected=True,
                last_action="blank",
                reason=reason,
                picture_confirmation="unverified",
                off_retry_pending=False,
            )
            return True

    def wake(self, reason: str, source: str = "", device: str = "") -> bool:
        with self._operation_lock:
            if not self.is_picture_off():
                return True

            now = time.monotonic()
            # A forced hotkey blank may finish after the monitor dequeues a
            # pending Raw Input wake. Recheck the newly established guard
            # after acquiring the operation lock so that stale input cannot
            # immediately undo the successful Picture Off command.
            if reason == "raw_input" and now < self.wake_not_before:
                return False
            if now < self.next_wake_attempt:
                return False

            ok = self.tv.send(str(self.config["wake_key"]))
            if not ok:
                if not hdmi_target_connected(self.config):
                    self._set_picture_off_state(False)
                    self._clear_pending_wake()
                    self._write_status(running=True, state="hdmi_disconnected",
                                 hdmi_connected=False, last_action="wake_blocked")
                    return False
                self.next_wake_attempt = now + 1.0
                if not self._report_auth_after_failure():
                    self._write_status(
                        running=True,
                        state="error",
                        last_action="wake_failed",
                        reason=reason,
                    )
                return False

            self._set_picture_off_state(False)
            with self._state_lock:
                self.off_retry_at = 0.0
                self.off_retry_token += 1
            self._clear_pending_wake()
            self.next_wake_attempt = 0.0

            if source or device:
                self._logger.info(
                    "Picture wake (%s) source=%s device=%s",
                    reason,
                    source or "<unknown>",
                    device or "<unknown>",
                )
            else:
                self._logger.info("Picture wake (%s)", reason)

            self._write_status(
                running=True,
                state="awake",
                hdmi_connected=True,
                last_action="wake",
                reason=reason,
                source=source,
                device=device,
            )
            return True

    def handle_hotkey(self) -> None:
        # KEY_PICTURE_OFF is a TV-side toggle. A second press while the local
        # off intent is active must not brighten the panel.
        # One-way action while awake: Ctrl+Alt+P requests Picture Off.
        #
        # Raw keyboard input for the P key may arrive around the same time.
        # Suppress any candidate wake for 600 ms and force the off command.
        now = time.monotonic()
        with self._input_lock:
            self.hotkey_input_suppress_until = now + 0.60
            if self.pending_input_source == "keyboard:vkey=0x50":
                self.pending_input_wake_at = 0.0
                self.pending_input_source = ""
                self.pending_input_device = ""
            self.mouse_motion.clear()

        if self.is_picture_off():
            self._logger.info("Picture Off hotkey ignored: local off intent already active")
            return

        self._logger.info(
            "WM_HOTKEY action; local_picture_off=%s",
            self.is_picture_off(),
        )
        with self._state_lock:
            self.off_retry_token += 1
            self.off_retry_at = 0.0
            self.off_retry_count = 0
        self.blank("hotkey")

    def _retry_rejected_hotkey(self, now: float) -> None:
        with self._state_lock:
            due = self.off_retry_at > 0.0 and now >= self.off_retry_at
            token = self.off_retry_token
        if due:
            self._logger.info("Retrying explicitly rejected Picture Off command")
            self.blank("hotkey_retry", force=True, retry_token=token)

    def _device_is_ignored(self, device: str) -> bool:
        d = device.lower()
        return any(token in d for token in self.config["ignored_input_device_substrings"])

    def _schedule_raw_wake(
        self,
        source: str,
        device: str,
        delay_ms: int | None = None,
    ) -> None:
        now = time.monotonic()
        delay = (
            int(self.config["input_wake_debounce_ms"])
            if delay_ms is None
            else max(0, int(delay_ms))
        ) / 1000.0

        with self._input_lock:
            if now < self.hotkey_input_suppress_until and source == "keyboard:vkey=0x50":
                self._logger.info(
                    "Raw wake candidate suppressed by hotkey arbitration "
                    "source=%s device=%s",
                    source,
                    device,
                )
                return

            due = now + delay
            if self.pending_input_wake_at <= 0.0 or due < self.pending_input_wake_at:
                self.pending_input_wake_at = due
                self.pending_input_source = source
                self.pending_input_device = device
                self._logger.info(
                    "Raw wake scheduled in %d ms source=%s device=%s",
                    int(delay * 1000),
                    source,
                    device,
                )

    def handle_raw_input(self, event: dict) -> None:
        if not self.is_picture_off():
            now = time.monotonic()
            kind = event.get("kind")
            vkey = int(event.get("vkey", 0))
            qualified = (
                (kind == "keyboard" and event.get("keydown", False)
                 and vkey not in MODIFIER_VKS and vkey not in (0, 0xFF))
                or kind in {"mouse_button", "mouse_wheel"}
            )
            if qualified and now >= self.hotkey_input_suppress_until and \
               not self._device_is_ignored(str(event.get("device", ""))):
                if self.next_off_attempt == float("inf") and \
                   hdmi_target_connected(self.config):
                    self.next_off_attempt = 0.0
                    self._logger.info("Picture Off idle timer rearmed by hardware input")
                with self._state_lock:
                    if self.off_retry_at > 0.0:
                        self.off_retry_at = 0.0
                        self.off_retry_token += 1
                        self._logger.info("Cancelled rejected Picture Off retry after hardware input")
            return

        now = time.monotonic()
        if now < self.wake_not_before:
            return

        device = str(event.get("device", "<unknown-device>"))
        if self._device_is_ignored(device):
            self._logger.info(
                "Ignored raw input from configured ignored device=%s kind=%s",
                device,
                event.get("kind"),
            )
            return

        kind = event.get("kind")

        if kind == "keyboard":
            if not event.get("keydown", False):
                return

            vkey = int(event.get("vkey", 0))
            if vkey in MODIFIER_VKS or vkey in (0, 0xFF):
                return

            source = f"keyboard:vkey=0x{vkey:02X}"
            self._schedule_raw_wake(source, device)
            return

        if kind == "mouse_button":
            flags = int(event.get("button_flags", 0))
            self._schedule_raw_wake(
                f"mouse_button:flags=0x{flags:04X}",
                device,
                delay_ms=80,
            )
            return

        if kind == "mouse_wheel":
            flags = int(event.get("button_flags", 0))
            self._schedule_raw_wake(
                f"mouse_wheel:flags=0x{flags:04X}",
                device,
                delay_ms=80,
            )
            return

        if kind == "mouse_move":
            if not self.config["enable_mouse_move_wake"]:
                return

            dx = int(event.get("dx", 0))
            dy = int(event.get("dy", 0))
            amount = abs(dx) + abs(dy)
            if amount <= 0:
                return

            threshold = int(self.config["mouse_wake_threshold_counts"])
            if threshold <= 0:
                self._schedule_raw_wake(
                    f"mouse_move:dx={dx},dy={dy},sum={amount}",
                    device,
                )
                return

            window = int(self.config["mouse_motion_window_ms"]) / 1000.0
            qualified = False
            total = amount

            with self._input_lock:
                last_time, old_total = self.mouse_motion.get(device, (0.0, 0))
                if (now - last_time) <= window:
                    total = old_total + amount
                self.mouse_motion[device] = (now, total)

                if total >= threshold:
                    self.mouse_motion.pop(device, None)
                    qualified = True

            if qualified:
                self._schedule_raw_wake(
                    f"mouse_move:threshold={threshold},sum={total},dx={dx},dy={dy}",
                    device,
                )

    def _display_required(self) -> bool:
        now = time.monotonic()
        if (now - self._display_required_checked_at) >= 2.0:
            self._display_required_checked_at = now
            try:
                self._display_required_cache = display_is_explicitly_required()
            except Exception as exc:
                self._logger.debug("Display-required query failed: %r", exc)
                self._display_required_cache = False
        return self._display_required_cache

    def _check_hdmi_connection(self, now: float) -> bool:
        if now < self._hdmi_next_check:
            return self._hdmi_last_connected is True
        self._hdmi_next_check = now + 1.0
        connected = hdmi_target_connected(self.config)
        # A command guard may have observed a disconnect between monitor polls.
        if connected and self.volume is not None:
            self.volume.on_hdmi_connected()
        if connected != self._hdmi_last_connected:
            self._hdmi_last_connected = connected
            self._logger.info("Bound local HDMI display %s", "connected" if connected else "disconnected")
            self._write_status(running=True,
                         state=self.picture_status(connected),
                         hdmi_connected=connected)
        if not connected:
            self.next_off_attempt = float("inf")
            if self.volume is not None:
                self.volume.disconnected()
            with self._state_lock:
                was_off = self.picture_off
                self.picture_off = False
                self.off_retry_at = 0.0
                self.off_retry_token += 1
            self._clear_pending_wake()
            if was_off:
                self._logger.info("Cleared local Picture Off intent after HDMI disconnect")
        return connected

    def picture_status(self, connected):
        if not connected:
            return "hdmi_disconnected"
        return "picture_off" if self.is_picture_off() else "awake"

    def monitor_loop(self) -> None:
        interval = int(self.config["poll_interval_ms"]) / 1000.0
        idle_threshold_ms = (
            max(0.0, float(self.config["idle_minutes"])) * 60_000.0
        )

        while not self._stop.is_set():
            try:
                now = time.monotonic()
                if not self._check_hdmi_connection(now):
                    self._stop.wait(interval)
                    continue
                self._retry_rejected_hotkey(now)

                # Raw Input wake candidates are intentionally delayed a little,
                # allowing a Ctrl+Alt+P WM_HOTKEY to cancel its own P key event.
                if self.is_picture_off():
                    due = 0.0
                    source = ""
                    device = ""
                    suppressed = False

                    with self._input_lock:
                        if (
                            self.pending_input_wake_at > 0.0
                            and now >= self.pending_input_wake_at
                        ):
                            if now < self.hotkey_input_suppress_until and \
                               self.pending_input_source == "keyboard:vkey=0x50":
                                self.pending_input_wake_at = 0.0
                                self.pending_input_source = ""
                                self.pending_input_device = ""
                                suppressed = True
                            else:
                                due = self.pending_input_wake_at
                                source = self.pending_input_source
                                device = self.pending_input_device
                                self.pending_input_wake_at = 0.0
                                self.pending_input_source = ""
                                self.pending_input_device = ""

                    if suppressed:
                        self._logger.info("Pending Raw Input wake cancelled by hotkey")
                    elif due > 0.0:
                        self.wake(
                            "raw_input",
                            source=source,
                            device=device,
                        )

                else:
                    # GetLastInputInfo is retained only for optional auto-OFF.
                    # It is no longer used to decide whether to WAKE.
                    auto_enabled = (
                        bool(self.config["enable_idle_off"])
                        and idle_threshold_ms > 0
                    )
                    if auto_enabled and now >= self.next_off_attempt:
                        idle = get_idle_ms()
                        if idle >= idle_threshold_ms:
                            keep_display = (
                                bool(self.config["respect_display_required"])
                                and self._display_required()
                            )
                            if not keep_display:
                                self.blank("idle")
                            else:
                                self._logger.debug(
                                    "Idle threshold reached but "
                                    "ES_DISPLAY_REQUIRED is active"
                                )
            except Exception as exc:
                self._logger.exception("Monitor loop error: %r", exc)

            self._stop.wait(interval)

    def stop(self) -> None:
        self._stop.set()
        if self._auth_thread:
            timeout = float(self.config["smartthings_command_timeout_seconds"]) + 1.0
            self._auth_thread.join(timeout=timeout)
        if self.volume:
            self.volume.stop()
        self.tv.close()


# ---------------- Process / hotkey checks ----------------

def acquire_single_instance() -> wintypes.HANDLE:
    handle = kernel32.CreateMutexW(
        None, False, "Local\\QN990FPictureController"
    )
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())

    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        raise RuntimeError("Samsung TV Picture Controller is already running.")
    return handle


def register_configured_hotkey_for_test(config: dict) -> None:
    modifiers, vk = parse_hotkey(str(config["hotkey"]))
    if not user32.RegisterHotKey(None, HOTKEY_ID, modifiers, vk):
        err = ctypes.get_last_error()
        raise RuntimeError(
            f"Could not register global hotkey {config['hotkey']} "
            f"(Win32 error {err}). Another program may already use it."
        )


def check_hotkey(config: dict) -> int:
    try:
        register_configured_hotkey_for_test(config)
        print(f"Hotkey {config['hotkey']} is available.")
        return 0
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        user32.UnregisterHotKey(None, HOTKEY_ID)


def remove_pid_file() -> None:
    try:
        if (
            PID_FILE.exists()
            and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid())
        ):
            PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def observe_native_hubdeck(volume_hook, controller, stop):
    marker = APP_DIR / "hubdeck-native-turns.enabled"
    while not stop.is_set() and not marker.is_file():
        stop.wait(5)
    if stop.is_set():
        return
    try:
        from hubdeck_native import NativeTurns
    except ImportError:
        logger.warning("HubDeck native observer not installed; rerun HubDeck Native setup.")
        return
    audio = volume_hook
    try:
        if not isinstance(audio, GlobalVolumeHotkeys):
            # Keyboard-hook fallback has no serial COM worker for external turns.
            # Start just the audio worker; never register a second keyboard hook.
            audio = GlobalVolumeHotkeys(lambda d, top: controller.handle_volume_key(d, top, wait_for_baseline=True))
            audio.start_audio_worker()
        hub = Path(os.environ["APPDATA"]) / "dev.hubdeck.app"
        NativeTurns(hub, marker, audio.submit_native_turn, stop, logger).run()
    except (OSError, RuntimeError) as exc:
        logger.warning("HubDeck native observer unavailable: %s", exc)
    finally:
        if audio is not volume_hook:
            audio.close()


def run_daemon(config: dict, *, suppress_startup_idle: bool = False,
               resume_picture_off: bool = False) -> int:
    mutex = None
    controller = None
    plugin = None
    console = None
    input_window = None
    volume_hook = None
    native_stop = threading.Event()

    try:
        mutex = acquire_single_instance()

        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
        atexit.register(remove_pid_file)
        write_status(running=True, state="starting", version="3.3")
        start_status_tray()

        controller = Controller(config, volume_menu=True, resume_picture_off=resume_picture_off)
        if suppress_startup_idle:
            # Rebinding restarts the daemon after a potentially long absence.
            # Wait for fresh local hardware input before any idle Picture Off.
            controller.next_off_attempt = float("inf")
        controller.start_authorization_monitor()
        if (APP_DIR / "remote_service.py").is_file():
            try:
                import remote_service
                console = remote_service.start(controller, config, APP_DIR, lambda: (
                    not controller._stop.is_set() and not controller.is_picture_off()
                    and hdmi_target_connected(config)), logger)
            except Exception as exc:
                logger.warning("Controller console unavailable (%s)", type(exc).__name__)
        if (APP_DIR / "hubdeck-plugin.enabled").is_file():
            try:
                from hubdeck_tv.bridge import start
                plugin = start(controller, config, sys.modules[__name__], APP_DIR,
                               lambda: hdmi_target_connected(config), controller.is_picture_off,
                               controller._operation_lock)
            except Exception as exc:
                logger.warning("HubDeck plugin bridge unavailable: %s", type(exc).__name__)
        input_window = RawInputWindow(config)
        input_window.create()
        if config["enable_volume_control"]:
            volume_hook = GlobalVolumeHotkeys(
                lambda direction, at_max: controller.handle_volume_key(
                    direction, at_max, wait_for_baseline=True)
            )
            try:
                volume_hook.install()
            except Exception as exc:
                logger.warning("Global volume keys unavailable; using keyboard-hook fallback: %r", exc)
                volume_hook = LowLevelVolumeHook(
                    lambda direction, at_max: controller.handle_volume_key(
                        direction, at_max, check_hdmi=False),
                    eligible=lambda: hdmi_target_connected(config),
                )
                volume_hook.install()

            threading.Thread(target=observe_native_hubdeck, args=(volume_hook, controller, native_stop),
                             name="HubDeck-NativeTurns", daemon=True).start()
        monitor = threading.Thread(
            target=controller.monitor_loop,
            name="QN990F-Monitor",
            daemon=True,
        )
        monitor.start()

        logger.info(
            "Controller v3.3 started. connection=%s TV=%s:%s hotkey=%s idle=%s min auto=%s "
            "mouse_move_wake=%s mouse_threshold=%s",
            config["control_method"],
            config["tv_ip"],
            config["port"],
            config["hotkey"],
            config["idle_minutes"],
            config["enable_idle_off"],
            config["enable_mouse_move_wake"],
            config["mouse_wake_threshold_counts"],
        )
        hdmi_connected = hdmi_target_connected(config)
        write_status(
            running=True,
            state=controller.picture_status(hdmi_connected),
            hdmi_connected=hdmi_connected,
            version="3.3",
            hotkey=config["hotkey"],
        )

        msg = MSG()
        while True:
            result = user32.GetMessageW(
                ctypes.byref(msg), None, 0, 0
            )
            if result == 0:
                break
            if result == -1:
                raise ctypes.WinError(ctypes.get_last_error())

            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

            if input_window.hotkey_event.is_set():
                input_window.hotkey_event.clear()
                logger.info("Windows delivered WM_HOTKEY")
                controller.handle_hotkey()

            for event in input_window.drain_raw_events():
                controller.handle_raw_input(event)

        return 0

    except Exception as exc:
        logger.exception("Controller stopped due to error: %r", exc)
        write_status(
            running=False,
            state="error",
            version="3.3",
            error=str(exc),
        )
        return 1
    finally:
        native_stop.set()
        for name, service in (("controller console", console), ("HubDeck bridge", plugin)):
            if service:
                try:
                    service.close()
                except Exception:
                    logger.exception("Could not close %s", name)
        if volume_hook is not None:
            volume_hook.close()
        if controller is not None:
            controller.stop()
        if input_window is not None:
            input_window.close()
        if mutex:
            kernel32.CloseHandle(mutex)
        remove_pid_file()
        write_status(running=False, state="stopped", version="3.3")


# ---------------- CLI ----------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Samsung TV Picture Controller for Windows"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--pair", action="store_true")
    mode.add_argument("--reauthorize", action="store_true")
    mode.add_argument("--test", action="store_true")
    mode.add_argument("--off", action="store_true")
    mode.add_argument("--wake", action="store_true")
    mode.add_argument("--check-hotkey", action="store_true")
    mode.add_argument("--self-test", action="store_true")
    mode.add_argument("--list-hdmi-targets", action="store_true")
    mode.add_argument("--diagnose-hdmi-targets", action="store_true")
    mode.add_argument("--read-ddc-volume", action="store_true")
    mode.add_argument("--plugin-ddc", nargs=2, help=argparse.SUPPRESS)
    mode.add_argument("--probe-volume", action="store_true",
                      help="Test all configured read paths; request one cloud refresh if stale (awake TV only)")
    mode.add_argument("--read-upnp-volume", action="store_true")
    mode.add_argument("--inspect-upnp", metavar="TV_IP")
    mode.add_argument("--bind-volume-upnp", metavar="TV_IP", help="Confirm and save a LAN volume reader")
    parser.add_argument("--volume-description", metavar="URL", help="Device description URL for --inspect-upnp")
    parser.add_argument("--suppress-startup-idle", action="store_true")
    parser.add_argument("--resume-picture-off", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.self_test:
        ok, message = self_test_structures()
        print(message)
        return 0 if ok else 6

    if args.list_hdmi_targets:
        try:
            print(json.dumps(active_hdmi_targets(), ensure_ascii=False))
            return 0
        except Exception as exc:
            print(f"Could not inspect active HDMI displays: {exc}", file=sys.stderr)
            return 7

    if args.diagnose_hdmi_targets:
        details = []
        try:
            selected = active_hdmi_targets(details)
            print(json.dumps({"sizes": {"path": ctypes.sizeof(_DISPLAY_PATH),
                                       "name": ctypes.sizeof(_DISPLAY_NAME)},
                              "paths": details, "selected": selected}, ensure_ascii=False))
            return 0
        except Exception as exc:
            print(f"Could not inspect active HDMI displays: {exc}", file=sys.stderr)
            return 7

    try:
        config = load_config()
    except Exception as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        logger.exception("Configuration error")
        return 2

    if args.plugin_ddc:
        from hubdeck_tv.picture import windows_child
        def allowed_ddc():
            state = json.loads(STATUS_FILE.read_text(encoding="utf-8-sig"))
            return (state.get("running") and state.get("state") == "awake"
                    and (APP_DIR / "hubdeck-plugin.enabled").is_file()
                    and hdmi_target_connected(config))
        return windows_child(config, sys.modules[__name__], args.plugin_ddc[0], int(args.plugin_ddc[1]), allowed_ddc)

    if any((args.probe_volume, args.read_ddc_volume, args.read_upnp_volume, args.inspect_upnp, args.bind_volume_upnp)):
        from volume_readback import bind_upnp, probe_paths, upnp_volume
        try:
            def allowed():
                state = json.loads(STATUS_FILE.read_text(encoding="utf-8-sig"))
                return bool(state.get("running") and state.get("state") == "awake" and hdmi_target_connected(config))
            if not allowed():
                raise ValueError("Read deferred until the controller reports the bound HDMI TV awake")
            if args.bind_volume_upnp:
                if bind_upnp(CONFIG_FILE, args.bind_volume_upnp, args.volume_description or "", allowed):
                    print("LAN volume reader bound. Restart the controller when the picture is awake.")
                return 0
            if args.probe_volume:
                client = make_tv_client(config)
                try:
                    remote = None
                    if (APP_DIR / "ip-remote.json").is_file():
                        from samsung_ip_remote import configured
                        remote = configured(APP_DIR, config, allowed, logger)
                    result = probe_paths([sys.executable, "-B", str(Path(__file__).resolve())],
                                         client, allowed, logger, remote)
                    print(json.dumps(result))
                    return 0 if any(row.get("value") is not None for row in result.values()) else 7
                finally:
                    client.close()
            if args.read_ddc_volume:
                print(native_ddc_volume(config))
            else:
                host = args.inspect_upnp or config.get("volume_upnp_ip") or config.get("tv_ip")
                description = (args.volume_description if args.inspect_upnp else None) or config.get("volume_upnp_description", "")
                value, udn, url = upnp_volume(host, description,
                                              "" if args.inspect_upnp else config.get("volume_upnp_udn", ""),
                                              inspect=bool(args.inspect_upnp))
                print(json.dumps({"value": value, "volume_upnp_ip": host, "volume_upnp_udn": udn,
                                  "volume_upnp_description": url}) if args.inspect_upnp else value)
            return 0
        except Exception as exc:
            print(f"Volume read unavailable: {exc}", file=sys.stderr)
            return 7

    if args.check_hotkey:
        return check_hotkey(config)

    client = make_tv_client(config)

    if args.pair or args.reauthorize:
        if args.reauthorize and config["control_method"] != "smartthings":
            print("Reauthorization is only available in SmartThings mode.", file=sys.stderr)
            return 2
        if config["control_method"] == "smartthings":
            print("Validating SmartThings cloud access...")
            print("A browser will open if SmartThings sign-in is required.")
        else:
            print(
                f"Connecting to Samsung TV at "
                f"{config['tv_ip']}:{config['port']}..."
            )
            print(
                "If the TV asks whether to allow remote control, choose Allow."
            )
        try:
            if args.reauthorize:
                label = client.pair(force_login=True)
            else:
                label = client.pair()
            if config["control_method"] == "smartthings":
                print(f"SmartThings cloud access succeeded: {label}")
            else:
                print(f"Pairing succeeded. Token file: {TOKEN_FILE}")
            return 0
        except Exception as exc:
            print(f"Pairing failed: {exc}", file=sys.stderr)
            logger.exception("Pairing failed")
            return 3
        finally:
            client.close()

    if args.test:
        print(
            "Sending KEY_PICTURE_OFF. "
            "The screen should go black for about 2 seconds."
        )
        if not client.send(str(config["picture_off_key"])):
            print(
                "Failed to send Picture Off. See controller.log.",
                file=sys.stderr,
            )
            client.close()
            return 4
        time.sleep(2.0)
        print(f"Sending wake key {config['wake_key']}...")
        ok = client.send(str(config["wake_key"]))
        client.close()
        return 0 if ok else 5

    if args.off:
        ok = client.send(str(config["picture_off_key"]))
        client.close()
        return 0 if ok else 4

    if args.wake:
        ok = client.send(str(config["wake_key"]))
        client.close()
        return 0 if ok else 5

    client.close()

    ok, message = self_test_structures()
    if not ok:
        logger.error(message)
        print(message, file=sys.stderr)
        return 6
    logger.info(message)

    return run_daemon(config, suppress_startup_idle=args.suppress_startup_idle,
                      resume_picture_off=args.resume_picture_off)


if __name__ == "__main__":
    raise SystemExit(main())
