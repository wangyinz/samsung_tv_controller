#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ctypes
from ctypes import (
    c_bool, c_double, c_int32, c_long, c_uint8, c_uint32, c_ulong,
    c_void_p, POINTER, Structure,
)
import fcntl
import hashlib
from datetime import datetime, timedelta, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from samsungtvws import SamsungTVWS

if sys.platform != "darwin":
    raise SystemExit("This controller is for macOS only.")

APP_DIR = Path.home() / "Library" / "Application Support" / "QN990FController"
CONFIG_FILE = APP_DIR / "config.json"
TOKEN_FILE = APP_DIR / "samsung-token.txt"
LOG_FILE = APP_DIR / "controller.log"
STATUS_FILE = APP_DIR / "status.json"
HEALTH_FILE = APP_DIR / "health.json"
LOCK_FILE = APP_DIR / "controller.lock"
SMARTTHINGS_LOCK_FILE = APP_DIR / "smartthings.lock"
REBIND_IDLE_GUARD_FILE = APP_DIR / "hdmi-rebind-no-idle-off"
SMARTTHINGS_CREDENTIALS_FILE = (
    Path.home() / "Library" / "Application Support"
    / "@smartthings" / "cli" / "credentials.json"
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
HID_START_RETRY_SECONDS = (5.0, 15.0, 30.0)
_health_lock = threading.Lock()
APP_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_CONFIG = {
    "control_method": "lan",
    "tv_ip": "",
    "port": 8002,
    "idle_minutes": 10.0,
    "enable_idle_off": True,
    "respect_display_required": True,
    "hotkey": "Ctrl+Cmd+P",
    "picture_off_key": "KEY_PICTURE_OFF",
    "wake_key": "KEY_RETURN",
    "wake_guard_ms": 800,
    "poll_interval_ms": 50,
    "input_wake_debounce_ms": 180,
    "enable_mouse_move_wake": False,
    "mouse_wake_threshold_counts": 24,
    "mouse_motion_window_ms": 500,
    "socket_timeout_seconds": 5.0,
    "key_press_delay_seconds": 0.05,
    "remote_name": "Samsung-TV-Picture-Controller",
    "smartthings_cli": str(APP_DIR / "smartthings"),
    "smartthings_no_browser_dir": str(APP_DIR / "noninteractive-bin"),
    "smartthings_profile": "local.qn990f.picture-controller",
    "smartthings_device_id": "",
    "smartthings_command_timeout_seconds": 20.0,
    "smartthings_auth_check_interval_seconds": 1800.0,
    "enable_volume_control": True,
    "tv_audio_output_uid": "",
    "tv_hdmi_edid_sha256": "",
    "tv_volume_floor": 10,
    "tv_volume_refresh_seconds": 30.0,
}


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
_status_hdmi_connected = None
_hdmi_probe_warning_at = 0.0
_hdmi_probe_warning_lock = threading.Lock()
logger.setLevel(logging.INFO)
if not logger.handlers:
    h = BoundedRotatingFileHandler(
        LOG_FILE,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
        errors="backslashreplace",
    )
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(h)


def fourcc(text: str) -> int:
    v = 0
    for ch in text.encode("ascii"):
        v = (v << 8) | ch
    return v


def physical_audio_output_uid(uid):
    return re.sub(r"_[0-9A-Fa-f]{8}$", "", str(uid).strip()).casefold()


def audio_output_matches(bound_uid, current_uid):
    bound = physical_audio_output_uid(bound_uid)
    current = physical_audio_output_uid(current_uid)
    return bool(bound) and bound == current


def _hdmi_edid(edid):
    """An attached display must advertise an HDMI vendor data block."""
    if not isinstance(edid, bytes) or len(edid) < 128 or edid[:8] != bytes.fromhex("00ffffffffffff00"):
        return False
    if len(edid) < (int(edid[126]) + 1) * 128 or sum(edid[:128]) % 256:
        return False
    for index in range(min(edid[126], len(edid) // 128 - 1)):
        extension = edid[(index + 1) * 128:(index + 2) * 128]
        if len(extension) != 128 or extension[0] != 2 or sum(extension) % 256:
            continue
        end = extension[2]
        if end < 4 or end > 127:
            continue
        position = 4
        while position < min(end, 127):
            header = extension[position]
            size = header & 31
            next_position = position + 1 + size
            if next_position > end or next_position > 127:
                break
            if header >> 5 == 3 and size >= 3 and extension[position + 1:position + 4] in (
                bytes.fromhex("030c00"), bytes.fromhex("d85dc4")
            ):
                return True
            position = next_position
    return False


def _online_display_ids(with_ids=False):
    coregraphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    coregraphics.CGGetOnlineDisplayList.argtypes = [c_uint32, POINTER(c_uint32), POINTER(c_uint32)]
    coregraphics.CGGetOnlineDisplayList.restype = c_int32
    count = c_uint32()
    if coregraphics.CGGetOnlineDisplayList(0, None, ctypes.byref(count)) != 0 or count.value > 32:
        raise RuntimeError("Could not enumerate online displays")
    displays = (c_uint32 * count.value)()
    if coregraphics.CGGetOnlineDisplayList(count.value, displays, ctypes.byref(count)) != 0:
        raise RuntimeError("Could not enumerate online displays")
    for name in ("CGDisplayVendorNumber", "CGDisplayModelNumber", "CGDisplaySerialNumber"):
        fn = getattr(coregraphics, name)
        fn.argtypes = [c_uint32]
        fn.restype = c_uint32
    identities = [(
        int(coregraphics.CGDisplayVendorNumber(display)),
        int(coregraphics.CGDisplayModelNumber(display)),
        int(coregraphics.CGDisplaySerialNumber(display)),
    ) for display in displays]
    return list(zip(displays, identities)) if with_ids else identities


def _active_native_hdmi_port(properties, ancestors, parent_connected):
    """Fail closed on cached EDID from a disconnected Apple Silicon HDMI port."""
    return (
        parent_connected is True
        and "applehdmiportcontroller" in ancestors
        and properties.get("Active") is True
        and properties.get("HPD_StateDescription") == "High"
        and properties.get("DriverStatusDescription") == "Ready"
        and properties.get("RoleDescription") == "Source"
    )


def _hdmi_display_edids():
    """Read live EDID only from native, wired I/O Kit display providers."""
    iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
    iokit.IOServiceMatching.restype = c_void_p
    iokit.IOServiceGetMatchingServices.argtypes = [c_uint32, c_void_p, POINTER(c_uint32)]
    iokit.IOServiceGetMatchingServices.restype = c_int32
    iokit.IOIteratorNext.argtypes = [c_uint32]
    iokit.IOIteratorNext.restype = c_uint32
    iokit.IOObjectRelease.argtypes = [c_uint32]
    iokit.IORegistryEntryGetParentEntry.argtypes = [c_uint32, ctypes.c_char_p, POINTER(c_uint32)]
    iokit.IORegistryEntryGetParentEntry.restype = c_int32
    iokit.IOObjectGetClass.argtypes = [c_uint32, ctypes.c_void_p]
    iokit.IOObjectGetClass.restype = c_int32
    iokit.IORegistryEntryGetRegistryEntryID.argtypes = [c_uint32, POINTER(ctypes.c_uint64)]
    iokit.IORegistryEntryGetRegistryEntryID.restype = c_int32
    iokit.IORegistryEntryCreateCFProperty.argtypes = [c_uint32, c_void_p, c_void_p, c_uint32]
    iokit.IORegistryEntryCreateCFProperty.restype = c_void_p
    cf.CFStringCreateWithCString.argtypes = [c_void_p, ctypes.c_char_p, c_uint32]
    cf.CFStringCreateWithCString.restype = c_void_p
    cf.CFRelease.argtypes = [c_void_p]
    cf.CFGetTypeID.argtypes = [c_void_p]
    cf.CFGetTypeID.restype = c_ulong
    cf.CFDataGetTypeID.restype = c_ulong
    cf.CFDataGetLength.argtypes = [c_void_p]
    cf.CFDataGetLength.restype = c_long
    cf.CFDataGetBytePtr.argtypes = [c_void_p]
    cf.CFDataGetBytePtr.restype = POINTER(c_uint8)
    cf.CFBooleanGetTypeID.restype = c_ulong
    cf.CFBooleanGetValue.argtypes = [c_void_p]
    cf.CFBooleanGetValue.restype = c_bool
    cf.CFStringGetTypeID.restype = c_ulong
    cf.CFStringGetCString.argtypes = [c_void_p, ctypes.c_char_p, c_long, c_uint32]
    cf.CFStringGetCString.restype = c_bool

    def read_property(service, name):
        key = cf.CFStringCreateWithCString(None, name.encode("ascii"), 0x08000100)
        if not key:
            raise RuntimeError("Could not inspect display property")
        try:
            value = iokit.IORegistryEntryCreateCFProperty(service, key, None, 0)
        finally:
            cf.CFRelease(key)
        if not value:
            return None
        try:
            kind = cf.CFGetTypeID(value)
            if kind == cf.CFDataGetTypeID():
                length = cf.CFDataGetLength(value)
                if 128 <= length <= 2048:
                    return ctypes.string_at(cf.CFDataGetBytePtr(value), length)
            elif kind == cf.CFBooleanGetTypeID():
                return bool(cf.CFBooleanGetValue(value))
            elif kind == cf.CFStringGetTypeID():
                buffer = ctypes.create_string_buffer(256)
                if cf.CFStringGetCString(value, buffer, len(buffer), 0x08000100):
                    return buffer.value.decode("utf-8")
            return None
        finally:
            cf.CFRelease(value)

    edids = []
    seen_services = set()
    for service_class in (b"IODisplayConnect", b"AppleDisplay", b"IOPortTransportStateDisplayPort"):
        # Newer Apple Silicon exposes the EDID on the live port transport,
        # not on an AppleDisplay/IODisplayConnect node. It is still HDMI
        # downstream even though the SoC-side transport is named DisplayPort.
        modern_port = service_class == b"IOPortTransportStateDisplayPort"
        iterator = c_uint32()
        matching = iokit.IOServiceMatching(service_class)
        if not matching or iokit.IOServiceGetMatchingServices(0, matching, ctypes.byref(iterator)) != 0:
            raise RuntimeError("Could not enumerate physical displays")
        try:
            while service := iokit.IOIteratorNext(iterator.value):
                try:
                    service_id = ctypes.c_uint64()
                    if iokit.IORegistryEntryGetRegistryEntryID(service, ctypes.byref(service_id)) != 0:
                        continue
                    if service_id.value in seen_services:
                        continue
                    seen_services.add(service_id.value)
                    edid = read_property(service, "EDID" if modern_port else "IODisplayEDID")
                    if not _hdmi_edid(edid):
                        continue
                    ancestors = []
                    parent_connected = False
                    current = service
                    held = []
                    try:
                        for _ in range(32):
                            parent = c_uint32()
                            if iokit.IORegistryEntryGetParentEntry(current, b"IOService", ctypes.byref(parent)) != 0:
                                break
                            held.append(parent.value)
                            class_name = ctypes.create_string_buffer(128)
                            if iokit.IOObjectGetClass(parent.value, class_name) != 0:
                                break
                            ancestors.append(class_name.value.decode("ascii", "replace").lower())
                            if ancestors[-1] == "applehdmiportcontroller":
                                parent_connected = read_property(parent.value, "ConnectionActive") is True
                            current = parent.value
                    finally:
                        for parent in held:
                            iokit.IOObjectRelease(parent)
                    if any(word in name for name in ancestors for word in
                           ("airplay", "sidecar", "virtual", "remote", "displaylink")):
                        continue
                    if modern_port:
                        properties = {name: read_property(service, name) for name in (
                            "Active", "HPD_StateDescription", "DriverStatusDescription", "RoleDescription"
                        )}
                        if not _active_native_hdmi_port(properties, ancestors, parent_connected):
                            continue
                    elif not any(word in name for name in ancestors for word in
                                 ("ioframebuffer", "appledcp", "iomobileframebuffer")):
                        continue
                    edids.append(edid)
                finally:
                    iokit.IOObjectRelease(service)
        finally:
            iokit.IOObjectRelease(iterator.value)
    return edids


def available_hdmi_tv_bindings():
    """Match CoreGraphics online displays to physical HDMI EDID records."""
    online = _online_display_ids()
    bindings = []
    for edid in _hdmi_display_edids():
        vendor = int.from_bytes(edid[8:10], "big")
        product = int.from_bytes(edid[10:12], "little")
        serial = int.from_bytes(edid[12:16], "little")
        if vendor != 0x4c2d or online.count((vendor, product, serial)) != 1:
            continue
        bindings.append({
            "vendor": vendor, "product": product, "serial": serial,
            "edid_sha256": hashlib.sha256(edid).hexdigest(),
        })
    # Repeated identical EDIDs cannot identify the intended physical TV.
    hashes = [item["edid_sha256"] for item in bindings]
    return [item for item in bindings if hashes.count(item["edid_sha256"]) == 1]


def hdmi_tv_connected(cfg):
    global _hdmi_probe_warning_at
    expected = str(cfg.get("tv_hdmi_edid_sha256", "")).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        return False
    try:
        return any(item["edid_sha256"] == expected for item in available_hdmi_tv_bindings())
    except Exception as exc:
        with _hdmi_probe_warning_lock:
            now = time.monotonic()
            if now >= _hdmi_probe_warning_at:
                _hdmi_probe_warning_at = now + 60.0
                logger.warning("Cannot verify TV HDMI attachment: %s", exc)
        return False


class EventTypeSpec(Structure):
    _fields_ = [("eventClass", c_uint32), ("eventKind", c_uint32)]


class EventHotKeyID(Structure):
    _fields_ = [("signature", c_uint32), ("id", c_uint32)]


class CGPoint(Structure):
    _fields_ = [("x", c_double), ("y", c_double)]


class AudioObjectPropertyAddress(Structure):
    _fields_ = [
        ("mSelector", c_uint32),
        ("mScope", c_uint32),
        ("mElement", c_uint32),
    ]


class CFDictionaryKeyCallBacks(Structure):
    _fields_ = [
        ("version", c_long),
        ("retain", c_void_p),
        ("release", c_void_p),
        ("copy_description", c_void_p),
        ("equal", c_void_p),
        ("hash", c_void_p),
    ]


class CFDictionaryValueCallBacks(Structure):
    _fields_ = [
        ("version", c_long),
        ("retain", c_void_p),
        ("release", c_void_p),
        ("copy_description", c_void_p),
        ("equal", c_void_p),
    ]


class CFArrayCallBacks(Structure):
    _fields_ = [
        ("version", c_long),
        ("retain", c_void_p),
        ("release", c_void_p),
        ("copy_description", c_void_p),
        ("equal", c_void_p),
    ]


class MacOSBackend:
    K_EVENT_CLASS_KEYBOARD = fourcc("keyb")
    K_EVENT_HOTKEY_PRESSED = 5
    CMD_KEY = 0x0100
    SHIFT_KEY = 0x0200
    OPTION_KEY = 0x0800
    CONTROL_KEY = 0x1000
    K_CG_EVENT_SOURCE_STATE_COMBINED_SESSION = 0
    K_CG_EVENT_SOURCE_STATE_HID_SYSTEM = 1
    K_CG_ANY_INPUT_EVENT_TYPE = 0xFFFFFFFF
    K_CG_EVENT_LEFT_MOUSE_DOWN = 1
    K_CG_EVENT_RIGHT_MOUSE_DOWN = 3
    K_CG_EVENT_MOUSE_MOVED = 5
    K_CG_EVENT_KEY_DOWN = 10
    K_CG_EVENT_SCROLL_WHEEL = 22
    K_CG_EVENT_OTHER_MOUSE_DOWN = 25
    K_IOHID_REQUEST_TYPE_LISTEN_EVENT = 1
    K_IOHID_ACCESS_TYPE_GRANTED = 0
    K_IO_RETURN_EXCLUSIVE_ACCESS = ctypes.c_int32(0xE00002C5).value
    K_HID_PAGE_GENERIC_DESKTOP = 0x01
    K_HID_PAGE_KEYBOARD = 0x07
    K_HID_PAGE_CONSUMER = 0x0C
    K_HID_USAGE_GENERIC_DESKTOP_WHEEL = 0x38
    K_HID_USAGE_KEYBOARD_VOLUME_UP = 0x80
    K_HID_USAGE_KEYBOARD_VOLUME_DOWN = 0x81
    K_HID_USAGE_CONSUMER_VOLUME_INCREMENT = 0xE9
    K_HID_USAGE_CONSUMER_VOLUME_DECREMENT = 0xEA
    K_CF_NUMBER_SINT32_TYPE = 3
    K_CF_STRING_ENCODING_UTF8 = 0x08000100
    K_AUDIO_OBJECT_SYSTEM_OBJECT = 1
    K_AUDIO_OBJECT_PROPERTY_ELEMENT_MAIN = 0
    K_AUDIO_HARDWARE_PROPERTY_DEFAULT_OUTPUT_DEVICE = fourcc("dOut")
    K_AUDIO_OBJECT_PROPERTY_SCOPE_GLOBAL = fourcc("glob")
    K_AUDIO_OBJECT_PROPERTY_NAME = fourcc("lnam")
    K_AUDIO_OBJECT_PROPERTY_MANUFACTURER = fourcc("lmak")
    K_AUDIO_DEVICE_PROPERTY_DEVICE_UID = fourcc("uid ")
    K_AUDIO_DEVICE_PROPERTY_TRANSPORT_TYPE = fourcc("tran")
    K_AUDIO_DEVICE_PROPERTY_VOLUME_SCALAR = fourcc("volm")
    K_AUDIO_DEVICE_PROPERTY_SCOPE_OUTPUT = fourcc("outp")

    KEY_CODES = {
        "A":0x00,"S":0x01,"D":0x02,"F":0x03,"H":0x04,"G":0x05,
        "Z":0x06,"X":0x07,"C":0x08,"V":0x09,"B":0x0B,
        "Q":0x0C,"W":0x0D,"E":0x0E,"R":0x0F,"Y":0x10,"T":0x11,
        "1":0x12,"2":0x13,"3":0x14,"4":0x15,"6":0x16,"5":0x17,
        "9":0x19,"7":0x1A,"8":0x1C,"0":0x1D,
        "O":0x1F,"U":0x20,"I":0x22,"P":0x23,
        "L":0x25,"J":0x26,"K":0x28,"N":0x2D,"M":0x2E,
    }

    CALLBACK = ctypes.CFUNCTYPE(c_int32, c_void_p, c_void_p, c_void_p)
    HID_VALUE_CALLBACK = ctypes.CFUNCTYPE(
        None, c_void_p, c_int32, c_void_p, c_void_p
    )

    def __init__(self):
        ht = "/System/Library/Frameworks/Carbon.framework/Frameworks/HIToolbox.framework/HIToolbox"
        cg = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
        cf = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        ca = "/System/Library/Frameworks/CoreAudio.framework/CoreAudio"
        io = "/System/Library/Frameworks/IOKit.framework/IOKit"
        self.hitoolbox = ctypes.CDLL(ht)
        self.coregraphics = ctypes.CDLL(cg)
        self.corefoundation = ctypes.CDLL(cf)
        self.coreaudio = ctypes.CDLL(ca)
        self.iokit = ctypes.CDLL(io)

        self.hitoolbox.GetApplicationEventTarget.argtypes = []
        self.hitoolbox.GetApplicationEventTarget.restype = c_void_p
        self.hitoolbox.GetEventDispatcherTarget.argtypes = []
        self.hitoolbox.GetEventDispatcherTarget.restype = c_void_p
        self.hitoolbox.InstallEventHandler.argtypes = [
            c_void_p, self.CALLBACK, c_ulong, POINTER(EventTypeSpec),
            c_void_p, POINTER(c_void_p)
        ]
        self.hitoolbox.InstallEventHandler.restype = c_int32
        self.hitoolbox.RemoveEventHandler.argtypes = [c_void_p]
        self.hitoolbox.RemoveEventHandler.restype = c_int32
        self.hitoolbox.RegisterEventHotKey.argtypes = [
            c_uint32, c_uint32, EventHotKeyID, c_void_p, c_uint32, POINTER(c_void_p)
        ]
        self.hitoolbox.RegisterEventHotKey.restype = c_int32
        self.hitoolbox.UnregisterEventHotKey.argtypes = [c_void_p]
        self.hitoolbox.UnregisterEventHotKey.restype = c_int32
        self.hitoolbox.ReceiveNextEvent.argtypes = [
            c_ulong, POINTER(EventTypeSpec), c_double, c_uint8, POINTER(c_void_p)
        ]
        self.hitoolbox.ReceiveNextEvent.restype = c_int32
        self.hitoolbox.SendEventToEventTarget.argtypes = [c_void_p, c_void_p]
        self.hitoolbox.SendEventToEventTarget.restype = c_int32
        self.hitoolbox.ReleaseEvent.argtypes = [c_void_p]
        self.hitoolbox.ReleaseEvent.restype = None

        self.coregraphics.CGEventSourceSecondsSinceLastEventType.argtypes = [c_int32, c_uint32]
        self.coregraphics.CGEventSourceSecondsSinceLastEventType.restype = c_double
        self.coregraphics.CGEventSourceCounterForEventType.argtypes = [c_int32, c_uint32]
        self.coregraphics.CGEventSourceCounterForEventType.restype = c_uint32
        self.coregraphics.CGEventCreate.argtypes = [c_void_p]
        self.coregraphics.CGEventCreate.restype = c_void_p
        self.coregraphics.CGEventGetLocation.argtypes = [c_void_p]
        self.coregraphics.CGEventGetLocation.restype = CGPoint
        self.corefoundation.CFRelease.argtypes = [c_void_p]
        self.corefoundation.CFRelease.restype = None
        self.corefoundation.CFStringGetCString.argtypes = [
            c_void_p, ctypes.c_char_p, c_long, c_uint32,
        ]
        self.corefoundation.CFStringGetCString.restype = c_bool
        self.corefoundation.CFStringCreateWithCString.argtypes = [
            c_void_p, ctypes.c_char_p, c_uint32,
        ]
        self.corefoundation.CFStringCreateWithCString.restype = c_void_p
        self.corefoundation.CFNumberCreate.argtypes = [
            c_void_p, c_int32, c_void_p,
        ]
        self.corefoundation.CFNumberCreate.restype = c_void_p
        self.corefoundation.CFDictionaryCreate.argtypes = [
            c_void_p, POINTER(c_void_p), POINTER(c_void_p), c_long,
            POINTER(CFDictionaryKeyCallBacks), POINTER(CFDictionaryValueCallBacks),
        ]
        self.corefoundation.CFDictionaryCreate.restype = c_void_p
        self.corefoundation.CFArrayCreate.argtypes = [
            c_void_p, POINTER(c_void_p), c_long, POINTER(CFArrayCallBacks),
        ]
        self.corefoundation.CFArrayCreate.restype = c_void_p
        self.corefoundation.CFRunLoopGetCurrent.argtypes = []
        self.corefoundation.CFRunLoopGetCurrent.restype = c_void_p
        self.corefoundation.CFRunLoopRun.argtypes = []
        self.corefoundation.CFRunLoopRun.restype = None
        self.corefoundation.CFRunLoopStop.argtypes = [c_void_p]
        self.corefoundation.CFRunLoopStop.restype = None
        self._run_loop_default_mode = c_void_p.in_dll(
            self.corefoundation, "kCFRunLoopDefaultMode"
        )
        self._cf_dictionary_key_callbacks = CFDictionaryKeyCallBacks.in_dll(
            self.corefoundation, "kCFTypeDictionaryKeyCallBacks"
        )
        self._cf_dictionary_value_callbacks = CFDictionaryValueCallBacks.in_dll(
            self.corefoundation, "kCFTypeDictionaryValueCallBacks"
        )
        self._cf_array_callbacks = CFArrayCallBacks.in_dll(
            self.corefoundation, "kCFTypeArrayCallBacks"
        )
        self.iokit.IOHIDCheckAccess.argtypes = [c_int32]
        self.iokit.IOHIDCheckAccess.restype = c_int32
        self.iokit.IOHIDRequestAccess.argtypes = [c_int32]
        self.iokit.IOHIDRequestAccess.restype = c_bool
        self.iokit.IOHIDManagerCreate.argtypes = [c_void_p, c_uint32]
        self.iokit.IOHIDManagerCreate.restype = c_void_p
        self.iokit.IOHIDManagerOpen.argtypes = [c_void_p, c_uint32]
        self.iokit.IOHIDManagerOpen.restype = c_int32
        self.iokit.IOHIDManagerClose.argtypes = [c_void_p, c_uint32]
        self.iokit.IOHIDManagerClose.restype = c_int32
        self.iokit.IOHIDManagerSetDeviceMatchingMultiple.argtypes = [c_void_p, c_void_p]
        self.iokit.IOHIDManagerSetDeviceMatchingMultiple.restype = None
        self.iokit.IOHIDManagerSetInputValueMatchingMultiple.argtypes = [
            c_void_p, c_void_p,
        ]
        self.iokit.IOHIDManagerSetInputValueMatchingMultiple.restype = None
        self.iokit.IOHIDManagerRegisterInputValueCallback.argtypes = [
            c_void_p, self.HID_VALUE_CALLBACK, c_void_p,
        ]
        self.iokit.IOHIDManagerRegisterInputValueCallback.restype = None
        self.iokit.IOHIDManagerScheduleWithRunLoop.argtypes = [
            c_void_p, c_void_p, c_void_p,
        ]
        self.iokit.IOHIDManagerScheduleWithRunLoop.restype = None
        self.iokit.IOHIDManagerUnscheduleFromRunLoop.argtypes = [
            c_void_p, c_void_p, c_void_p,
        ]
        self.iokit.IOHIDManagerUnscheduleFromRunLoop.restype = None
        self.iokit.IOHIDValueGetElement.argtypes = [c_void_p]
        self.iokit.IOHIDValueGetElement.restype = c_void_p
        self.iokit.IOHIDValueGetIntegerValue.argtypes = [c_void_p]
        self.iokit.IOHIDValueGetIntegerValue.restype = c_long
        self.iokit.IOHIDElementGetUsagePage.argtypes = [c_void_p]
        self.iokit.IOHIDElementGetUsagePage.restype = c_uint32
        self.iokit.IOHIDElementGetUsage.argtypes = [c_void_p]
        self.iokit.IOHIDElementGetUsage.restype = c_uint32
        self.coreaudio.AudioObjectGetPropertyData.argtypes = [
            c_uint32, POINTER(AudioObjectPropertyAddress), c_uint32,
            c_void_p, POINTER(c_uint32), c_void_p,
        ]
        self.coreaudio.AudioObjectGetPropertyData.restype = c_int32
        self.coreaudio.AudioObjectGetPropertyDataSize.argtypes = [
            c_uint32, POINTER(AudioObjectPropertyAddress), c_uint32, c_void_p, POINTER(c_uint32),
        ]
        self.coreaudio.AudioObjectGetPropertyDataSize.restype = c_int32
        from teams_audio import SliderGesture
        self.teams_slider = SliderGesture()
        self.hubdeck_keys = queue.Queue(maxsize=64)

        self._handler_ref = c_void_p()
        self._hotkey_ref = c_void_p()
        self._callback = None
        self._hotkey_event = threading.Event()
        self._registered = False
        self._dispatcher_target = c_void_p()
        self._input_poll_lock = threading.Lock()
        self._last_input_snapshot = None
        self._volume_hid_manager = c_void_p()
        self._volume_hid_callback = None
        self._volume_cf_refs = []
        self._volume_run_loop = c_void_p()
        self._volume_thread = None

    def idle_seconds(self) -> float:
        return max(0.0, float(self.coregraphics.CGEventSourceSecondsSinceLastEventType(
            self.K_CG_EVENT_SOURCE_STATE_COMBINED_SESSION,
            self.K_CG_ANY_INPUT_EVENT_TYPE
        )))

    def input_monitoring_access(self):
        value = int(self.iokit.IOHIDCheckAccess(self.K_IOHID_REQUEST_TYPE_LISTEN_EVENT))
        return {0: "granted", 1: "denied", 2: "unknown"}.get(value, f"unknown:{value}")

    def request_input_monitoring_access(self):
        self.iokit.IOHIDRequestAccess(self.K_IOHID_REQUEST_TYPE_LISTEN_EVENT)
        return self.input_monitoring_access()

    def _audio_property(self, object_id, selector, scope, value, element=0):
        address = AudioObjectPropertyAddress(
            selector, scope, element
        )
        size = c_uint32(ctypes.sizeof(value))
        status = self.coreaudio.AudioObjectGetPropertyData(
            object_id, ctypes.byref(address), 0, None,
            ctypes.byref(size), ctypes.byref(value),
        )
        if status != 0:
            raise RuntimeError(f"AudioObjectGetPropertyData failed: OSStatus {status}")
        return value.value

    def _audio_string_property(self, object_id, selector):
        value = c_void_p()
        self._audio_property(
            object_id,
            selector,
            self.K_AUDIO_OBJECT_PROPERTY_SCOPE_GLOBAL,
            value,
        )
        if not value:
            return ""
        try:
            buffer = ctypes.create_string_buffer(1024)
            if not self.corefoundation.CFStringGetCString(
                value,
                buffer,
                len(buffer),
                self.K_CF_STRING_ENCODING_UTF8,
            ):
                raise RuntimeError("CFStringGetCString failed for audio device property.")
            return buffer.value.decode("utf-8")
        finally:
            self.corefoundation.CFRelease(value)

    def audio_uint(self, object_id, selector):
        return self._audio_property(object_id, fourcc(selector), fourcc("glob"), c_uint32())

    def audio_string(self, object_id, selector):
        return self._audio_string_property(object_id, fourcc(selector))

    def audio_ids(self, object_id, selector, scope):
        address = ctypes.byref(AudioObjectPropertyAddress(fourcc(selector), fourcc(scope), 0))
        size = c_uint32()
        status = self.coreaudio.AudioObjectGetPropertyDataSize(
            object_id, address, 0, None, ctypes.byref(size))
        if status or size.value % 4 or size.value > 65536:
            raise RuntimeError("Unavailable Core Audio object list: " + selector)
        if not size.value:
            return []
        objects = (c_uint32 * (size.value // 4))()
        status = self.coreaudio.AudioObjectGetPropertyData(
            object_id, address, 0, None, ctypes.byref(size), objects)
        if status or size.value % 4 or size.value > ctypes.sizeof(objects):
            raise RuntimeError("Core Audio object list changed: " + selector)
        return list(objects[:size.value // 4])

    def default_output_id(self):
        device_id = self.audio_uint(1, "dOut")
        if not device_id:
            raise RuntimeError("Core Audio has no default output device.")
        return device_id

    def default_audio_output_info(self):
        return self.audio_device_info(self.default_output_id())

    def audio_device_info(self, device_id):
        transport = c_uint32()
        self._audio_property(
            device_id,
            self.K_AUDIO_DEVICE_PROPERTY_TRANSPORT_TYPE,
            self.K_AUDIO_OBJECT_PROPERTY_SCOPE_GLOBAL,
            transport,
        )
        uid = self._audio_string_property(
            device_id, self.K_AUDIO_DEVICE_PROPERTY_DEVICE_UID
        )
        return {
            "name": self._audio_string_property(
                device_id, self.K_AUDIO_OBJECT_PROPERTY_NAME
            ),
            "manufacturer": self._audio_string_property(
                device_id, self.K_AUDIO_OBJECT_PROPERTY_MANUFACTURER
            ),
            "uid": uid,
            "physical_uid": physical_audio_output_uid(uid),
            "transport": transport.value.to_bytes(4, "big").decode(
                "ascii", errors="replace"
            ),
        }

    def volume_scalars(self, device_id):
        volumes = []
        for element in (0, 1, 2):
            volume = ctypes.c_float()
            try:
                self._audio_property(
                    device_id,
                    self.K_AUDIO_DEVICE_PROPERTY_VOLUME_SCALAR,
                    self.K_AUDIO_DEVICE_PROPERTY_SCOPE_OUTPUT,
                    volume,
                    element,
                )
            except RuntimeError:
                continue
            volumes.append(float(volume.value))
        return volumes

    def system_volume_state(self):
        volumes = self.volume_scalars(self.default_output_id())
        # Fixed-volume HDMI devices expose no writable scalar; in that case
        # local volume is effectively already at its ceiling.
        adjustable = bool(volumes)
        return adjustable, not adjustable or all(value >= 0.999 for value in volumes)

    def output_route(self, bound_uid):
        from teams_audio import LOOPBACK_UID, playback_device
        device = self.default_output_id()
        info = self.audio_device_info(device)
        if info["transport"] == "virt" and info["uid"] == LOOPBACK_UID:
            sink = playback_device(self, device, bound_uid, audio_output_matches)
            if sink and self.default_output_id() == device:
                return False, True, True, sink
            # The loopback is never itself a bindable physical sink.
            return True, False, False, None
        volumes = self.volume_scalars(device)
        if volumes:
            return True, all(v >= .999 for v in volumes), False, None
        return False, True, audio_output_matches(bound_uid, info["uid"]), info

    def teams_slider_level(self, route):
        if self.default_output_id() != route[0]:
            return None
        try:
            scalar = self._audio_property(route[0], fourcc("volm"), fourcc("outp"), ctypes.c_float())
        except RuntimeError:
            return None
        return round(100 * scalar) if 0 <= scalar <= 1 else None

    def system_volume_is_max(self) -> bool:
        return self.system_volume_state()[1]

    @classmethod
    def _volume_direction_for_hid_usage(cls, usage_page, usage):
        if (usage_page, usage) in {
            (cls.K_HID_PAGE_KEYBOARD, cls.K_HID_USAGE_KEYBOARD_VOLUME_UP),
            (cls.K_HID_PAGE_CONSUMER, cls.K_HID_USAGE_CONSUMER_VOLUME_INCREMENT),
        }:
            return "up"
        if (usage_page, usage) in {
            (cls.K_HID_PAGE_KEYBOARD, cls.K_HID_USAGE_KEYBOARD_VOLUME_DOWN),
            (cls.K_HID_PAGE_CONSUMER, cls.K_HID_USAGE_CONSUMER_VOLUME_DECREMENT),
        }:
            return "down"
        return None

    @classmethod
    def _hid_input_for_usage(cls, usage_page, usage, value):
        if (
            usage_page == cls.K_HID_PAGE_GENERIC_DESKTOP
            and usage == cls.K_HID_USAGE_GENERIC_DESKTOP_WHEEL
        ):
            return "mouse_wheel" if value != 0 else None
        direction = cls._volume_direction_for_hid_usage(usage_page, usage)
        return f"volume_{direction}" if direction and value > 0 else None

    def _create_hid_matching(self, usages, page_name, usage_name):
        refs = []

        def cf_string(value):
            ref = self.corefoundation.CFStringCreateWithCString(
                None, value.encode("utf-8"), self.K_CF_STRING_ENCODING_UTF8
            )
            if not ref:
                raise RuntimeError(f"CFStringCreateWithCString failed for {value}.")
            refs.append(c_void_p(ref))
            return ref

        def cf_number(value):
            raw = c_int32(value)
            ref = self.corefoundation.CFNumberCreate(
                None, self.K_CF_NUMBER_SINT32_TYPE, ctypes.byref(raw)
            )
            if not ref:
                raise RuntimeError(f"CFNumberCreate failed for {value}.")
            refs.append(c_void_p(ref))
            return ref

        page_key = cf_string(page_name)
        usage_key = cf_string(usage_name)
        dictionaries = []
        for usage_page, usage in usages:
            keys = (c_void_p * 2)(page_key, usage_key)
            values = (c_void_p * 2)(cf_number(usage_page), cf_number(usage))
            dictionary = self.corefoundation.CFDictionaryCreate(
                None, keys, values, 2,
                ctypes.byref(self._cf_dictionary_key_callbacks),
                ctypes.byref(self._cf_dictionary_value_callbacks),
            )
            if not dictionary:
                raise RuntimeError("CFDictionaryCreate failed for HID matching.")
            dictionaries.append(dictionary)
            refs.append(c_void_p(dictionary))
        values = (c_void_p * len(dictionaries))(*dictionaries)
        array = self.corefoundation.CFArrayCreate(
            None, values, len(dictionaries), ctypes.byref(self._cf_array_callbacks)
        )
        if not array:
            raise RuntimeError("CFArrayCreate failed for HID matching.")
        refs.append(c_void_p(array))
        return array, refs

    def _create_device_hid_matching(self):
        # Match interfaces, not every HID device on the machine. For example,
        # Magic Keyboard's vendor-specific 0xff00/0x4b interface rejects Open
        # with Unsupported and must not disable the working keyboard/mouse HID
        # interfaces. The manager continues discovering matching hot-plug devices.
        return self._create_hid_matching(
            ((0x01, 0x01), (0x01, 0x02), (0x01, 0x06),
             (0x01, 0x07), (0x01, 0x80), (0x0c, 0x01)),
            "PrimaryUsagePage", "PrimaryUsage",
        )

    def _create_volume_hid_matching(self):
        # Device selection and event-value selection are separate filters.
        return self._create_hid_matching((
            (self.K_HID_PAGE_GENERIC_DESKTOP, self.K_HID_USAGE_GENERIC_DESKTOP_WHEEL),
            (self.K_HID_PAGE_KEYBOARD, self.K_HID_USAGE_KEYBOARD_VOLUME_UP),
            (self.K_HID_PAGE_KEYBOARD, self.K_HID_USAGE_KEYBOARD_VOLUME_DOWN),
            (self.K_HID_PAGE_CONSUMER, self.K_HID_USAGE_CONSUMER_VOLUME_INCREMENT),
            (self.K_HID_PAGE_CONSUMER, self.K_HID_USAGE_CONSUMER_VOLUME_DECREMENT),
        ), "UsagePage", "Usage")

    def register_volume_keys(
        self, handler=None, wheel_handler=None, request_access=False
    ):
        access = self.iokit.IOHIDCheckAccess(self.K_IOHID_REQUEST_TYPE_LISTEN_EVENT)
        if access != self.K_IOHID_ACCESS_TYPE_GRANTED and request_access:
            self.iokit.IOHIDRequestAccess(self.K_IOHID_REQUEST_TYPE_LISTEN_EVENT)
            access = self.iokit.IOHIDCheckAccess(self.K_IOHID_REQUEST_TYPE_LISTEN_EVENT)
        if access != self.K_IOHID_ACCESS_TYPE_GRANTED:
            raise RuntimeError(
                "macOS denied direct HID input; grant Input Monitoring "
                "permission to the controller's Python runtime."
            )

        ready = threading.Event()
        failure = []

        def callback(_context, result, _sender, value):
            if result != 0 or not value:
                return
            element = self.iokit.IOHIDValueGetElement(value)
            if not element:
                return
            raw_value = int(self.iokit.IOHIDValueGetIntegerValue(value))
            usage_page = self.iokit.IOHIDElementGetUsagePage(element)
            usage = self.iokit.IOHIDElementGetUsage(element)
            hid_input = self._hid_input_for_usage(usage_page, usage, raw_value)
            if hid_input == "mouse_wheel":
                if wheel_handler is not None:
                    wheel_handler()
                return
            if not hid_input or handler is None:
                return
            direction = hid_input.removeprefix("volume_")
            logger.info("Volume HID input received: direction=%s", direction)
            try:
                routed = handler(direction)
                logger.info(
                    "Volume HID input handled: direction=%s routed=%s",
                    direction, routed,
                )
            except Exception as exc:
                logger.warning("Volume-key routing failed: %r", exc)

        self._volume_hid_callback = self.HID_VALUE_CALLBACK(callback)

        def run_hid_manager():
            refs = []
            manager = c_void_p()
            run_loop = c_void_p()
            scheduled = False
            opened = False
            close_clicks = None
            startup_error = None
            try:
                manager = c_void_p(self.iokit.IOHIDManagerCreate(None, 0))
                if not manager:
                    raise RuntimeError("IOHIDManagerCreate returned NULL.")
                device_matching, refs = self._create_device_hid_matching()
                self.iokit.IOHIDManagerSetDeviceMatchingMultiple(manager, device_matching)
                matching, value_refs = self._create_volume_hid_matching()
                refs.extend(value_refs)
                self._volume_cf_refs = refs
                self.iokit.IOHIDManagerSetInputValueMatchingMultiple(
                    manager, matching
                )
                self.iokit.IOHIDManagerRegisterInputValueCallback(
                    manager, self._volume_hid_callback, None
                )
                run_loop = c_void_p(self.corefoundation.CFRunLoopGetCurrent())
                self.iokit.IOHIDManagerScheduleWithRunLoop(
                    manager, run_loop, self._run_loop_default_mode
                )
                scheduled = True
                # Open may succeed for some devices yet return an error for
                # another. Always close that partially opened manager on exit.
                opened = True
                status = self.iokit.IOHIDManagerOpen(manager, 0)
                if status == self.K_IO_RETURN_EXCLUSIVE_ACCESS:
                    logger.info(
                        "Some HID devices are exclusively owned; using available devices."
                    )
                elif status != 0:
                    raise RuntimeError(f"IOHIDManagerOpen failed: IOReturn {status}.")
                self._volume_run_loop = run_loop
                self._volume_hid_manager = manager
                if handler and hasattr(self, "teams_slider"):
                    try:
                        from teams_audio import watch_control_center
                        try:
                            close_clicks = watch_control_center(self, run_loop, self.teams_slider, self._queue_hubdeck_key)
                        except (ImportError, AttributeError, OSError) as exc:
                            logger.warning("HubDeck media-key listener unavailable: %s", exc)
                        if close_clicks:
                            logger.info("HubDeck software volume-key listener ready")
                        else:
                            close_clicks = watch_control_center(self, run_loop, self.teams_slider)
                        logger.info("Control Center slider listener: %s", "ready" if close_clicks else "unavailable")
                    except (OSError, AttributeError) as exc:
                        logger.warning("Control Center slider listener unavailable: %s", exc)
                logger.info("Direct HID input manager started: access=%d", access)
                ready.set()
                self.corefoundation.CFRunLoopRun()
            except Exception as exc:
                startup_error = str(exc)
            finally:
                if close_clicks:
                    close_clicks()
                if scheduled:
                    self.iokit.IOHIDManagerUnscheduleFromRunLoop(
                        manager, run_loop, self._run_loop_default_mode
                    )
                if opened:
                    self.iokit.IOHIDManagerClose(manager, 0)
                if manager:
                    self.corefoundation.CFRelease(manager)
                for ref in reversed(refs):
                    self.corefoundation.CFRelease(ref)
                if startup_error is not None:
                    failure.append(startup_error)
                    ready.set()

        self._volume_thread = threading.Thread(
            target=run_hid_manager, daemon=True, name="QN990F-HIDInput"
        )
        self._volume_thread.start()
        if not ready.wait(2.0):
            raise RuntimeError("Timed out while starting direct volume-key input.")
        if failure:
            raise RuntimeError(failure[0])

    def _queue_hubdeck_key(self, direction, at=None):
        # Keep audio and HDMI queries out of the input tap's run loop.
        try:
            self.hubdeck_keys.put_nowait((time.monotonic() if at is None else at, direction))
        except queue.Full:
            pass  # Never replay a backlog of old knob turns.

    def unregister_volume_keys(self):
        if self._volume_run_loop:
            self.corefoundation.CFRunLoopStop(self._volume_run_loop)
        if self._volume_thread:
            self._volume_thread.join(timeout=1.0)
        self._volume_hid_manager = c_void_p()
        self._volume_run_loop = c_void_p()
        self._volume_thread = None
        self._volume_hid_callback = None
        self._volume_cf_refs = []

    def _input_snapshot(self):
        counter = self.coregraphics.CGEventSourceCounterForEventType
        state = self.K_CG_EVENT_SOURCE_STATE_HID_SYSTEM
        event = self.coregraphics.CGEventCreate(None)
        if not event:
            raise RuntimeError("CGEventCreate returned NULL.")
        try:
            point = self.coregraphics.CGEventGetLocation(event)
        finally:
            self.corefoundation.CFRelease(event)
        return {
            "keyboard": int(counter(state, self.K_CG_EVENT_KEY_DOWN)),
            "mouse_button": (
                int(counter(state, self.K_CG_EVENT_LEFT_MOUSE_DOWN)),
                int(counter(state, self.K_CG_EVENT_RIGHT_MOUSE_DOWN)),
                int(counter(state, self.K_CG_EVENT_OTHER_MOUSE_DOWN)),
            ),
            "mouse_wheel": int(counter(state, self.K_CG_EVENT_SCROLL_WHEEL)),
            "mouse_move": int(counter(state, self.K_CG_EVENT_MOUSE_MOVED)),
            "cursor": (float(point.x), float(point.y)),
        }

    def reset_input_baseline(self):
        with self._input_poll_lock:
            self._last_input_snapshot = self._input_snapshot()

    def poll_input_events(self):
        with self._input_poll_lock:
            current = self._input_snapshot()
            previous = self._last_input_snapshot
            self._last_input_snapshot = current

        if previous is None:
            return []

        events = []
        if current["keyboard"] != previous["keyboard"]:
            events.append({"kind": "keyboard"})
        if current["mouse_button"] != previous["mouse_button"]:
            events.append({"kind": "mouse_button"})
        if current["mouse_wheel"] != previous["mouse_wheel"]:
            events.append({"kind": "mouse_wheel"})
        if current["mouse_move"] != previous["mouse_move"]:
            old_x, old_y = previous["cursor"]
            new_x, new_y = current["cursor"]
            dx = new_x - old_x
            dy = new_y - old_y
            if dx != 0.0 or dy != 0.0:
                events.append({"kind": "mouse_move", "dx": dx, "dy": dy})
        return events

    def parse_hotkey(self, spec: str):
        parts = [p.strip().upper() for p in spec.split("+") if p.strip()]
        if len(parts) < 2:
            raise ValueError("Hotkey needs a modifier and an A-Z/0-9 key.")
        mmap = {
            "CTRL": self.CONTROL_KEY, "CONTROL": self.CONTROL_KEY,
            "CMD": self.CMD_KEY, "COMMAND": self.CMD_KEY,
            "SHIFT": self.SHIFT_KEY,
            "ALT": self.OPTION_KEY, "OPTION": self.OPTION_KEY, "OPT": self.OPTION_KEY,
        }
        key = parts[-1]
        if key not in self.KEY_CODES:
            raise ValueError("Hotkey final key must be A-Z or 0-9.")
        mods = 0
        for p in parts[:-1]:
            if p not in mmap:
                raise ValueError(f"Unsupported modifier: {p}")
            mods |= mmap[p]
        return self.KEY_CODES[key], mods

    def register_hotkey(self, spec: str):
        key_code, mods = self.parse_hotkey(spec)
        target = self.hitoolbox.GetApplicationEventTarget()
        if not target:
            raise RuntimeError("GetApplicationEventTarget returned NULL.")
        self._dispatcher_target = self.hitoolbox.GetEventDispatcherTarget()
        if not self._dispatcher_target:
            raise RuntimeError("GetEventDispatcherTarget returned NULL.")

        def cb(_next, _event, _user):
            self._hotkey_event.set()
            return 0

        self._callback = self.CALLBACK(cb)
        event_spec = EventTypeSpec(self.K_EVENT_CLASS_KEYBOARD, self.K_EVENT_HOTKEY_PRESSED)
        status = self.hitoolbox.InstallEventHandler(
            target, self._callback, 1, ctypes.byref(event_spec), None,
            ctypes.byref(self._handler_ref)
        )
        if status != 0:
            raise RuntimeError(f"InstallEventHandler failed: OSStatus {status}")

        hk_id = EventHotKeyID(fourcc("QN9F"), 1)
        status = self.hitoolbox.RegisterEventHotKey(
            key_code, mods, hk_id, target, 0, ctypes.byref(self._hotkey_ref)
        )
        if status != 0:
            self.unregister_hotkey()
            raise RuntimeError(
                f"Could not register global hotkey {spec}: OSStatus {status}. "
                "Another app/macOS may already own it."
            )
        self._registered = True

    def unregister_hotkey(self):
        if self._hotkey_ref:
            try: self.hitoolbox.UnregisterEventHotKey(self._hotkey_ref)
            except Exception: pass
        if self._handler_ref:
            try: self.hitoolbox.RemoveEventHandler(self._handler_ref)
            except Exception: pass
        self._hotkey_ref = c_void_p()
        self._handler_ref = c_void_p()
        self._callback = None
        self._registered = False
        self._dispatcher_target = c_void_p()

    def pump_events(self, timeout: float) -> bool:
        wait = max(0.0, float(timeout))
        while True:
            event = c_void_p()
            status = self.hitoolbox.ReceiveNextEvent(
                0, None, wait, 1, ctypes.byref(event)
            )
            if status == -9875:
                break
            if status != 0:
                raise RuntimeError(f"ReceiveNextEvent failed: OSStatus {status}")
            try:
                self.hitoolbox.SendEventToEventTarget(event, self._dispatcher_target)
            finally:
                self.hitoolbox.ReleaseEvent(event)
            wait = 0.0
        if self._hotkey_event.is_set():
            self._hotkey_event.clear()
            return True
        return False


def load_config():
    cfg = DEFAULT_CONFIG.copy()
    with CONFIG_FILE.open("r", encoding="utf-8-sig") as f:
        user_cfg = json.load(f)
    cfg.update(user_cfg)
    if "remote_name" not in user_cfg:
        cfg["remote_name"] = "QN990F-Mac-Controller"
    cfg["control_method"] = str(cfg.get("control_method", "lan")).strip().lower()
    if cfg["control_method"] not in {"lan", "smartthings"}:
        raise ValueError("control_method must be 'lan' or 'smartthings'.")
    cfg["tv_ip"] = str(cfg.get("tv_ip","")).strip()
    if cfg["control_method"] == "lan" and not cfg["tv_ip"]:
        raise ValueError("config.json has an empty tv_ip.")
    cfg["port"] = int(cfg.get("port",8002))
    cfg["idle_minutes"] = float(cfg.get("idle_minutes",10))
    cfg["enable_idle_off"] = bool(cfg.get("enable_idle_off", cfg["idle_minutes"] > 0))
    cfg["respect_display_required"] = bool(cfg.get("respect_display_required",True))
    cfg["wake_guard_ms"] = max(0, int(cfg.get("wake_guard_ms",800)))
    cfg["poll_interval_ms"] = max(25, int(cfg.get("poll_interval_ms",50)))
    cfg["input_wake_debounce_ms"] = max(
        50, int(cfg.get("input_wake_debounce_ms",180))
    )
    cfg["enable_mouse_move_wake"] = bool(
        cfg.get("enable_mouse_move_wake", False)
    )
    cfg["mouse_wake_threshold_counts"] = max(
        0, int(cfg.get("mouse_wake_threshold_counts",24))
    )
    cfg["mouse_motion_window_ms"] = max(
        100, int(cfg.get("mouse_motion_window_ms",500))
    )
    cfg["socket_timeout_seconds"] = max(1.0, float(cfg.get("socket_timeout_seconds",5)))
    cfg["key_press_delay_seconds"] = max(0.0, float(cfg.get("key_press_delay_seconds",0.05)))
    cfg["enable_volume_control"] = bool(cfg.get("enable_volume_control", True))
    cfg["tv_audio_output_uid"] = physical_audio_output_uid(
        cfg.get("tv_audio_output_uid", "")
    )
    cfg["tv_hdmi_edid_sha256"] = str(cfg.get("tv_hdmi_edid_sha256", "")).lower()
    cfg["tv_volume_floor"] = min(100, max(0, int(cfg.get("tv_volume_floor", 10))))
    cfg["tv_volume_refresh_seconds"] = max(
        30.0, float(cfg.get("tv_volume_refresh_seconds", 30.0))
    )
    cfg["remote_name"] = str(cfg.get("remote_name", "")).strip()
    if not cfg["remote_name"]:
        raise ValueError("remote_name cannot be empty.")
    if cfg["control_method"] == "smartthings":
        cfg["smartthings_cli"] = str(cfg.get("smartthings_cli", "")).strip()
        cfg["smartthings_no_browser_dir"] = str(
            cfg.get("smartthings_no_browser_dir", APP_DIR / "noninteractive-bin")
        ).strip()
        cfg["smartthings_profile"] = str(
            cfg.get("smartthings_profile", "local.qn990f.picture-controller")
        ).strip()
        cfg["smartthings_device_id"] = str(cfg.get("smartthings_device_id", "")).strip()
        if not cfg["smartthings_cli"]:
            raise ValueError("smartthings_cli is empty.")
        if not cfg["smartthings_no_browser_dir"]:
            raise ValueError("smartthings_no_browser_dir is empty.")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", cfg["smartthings_profile"]):
            raise ValueError("smartthings_profile contains unsupported characters.")
        if not re.fullmatch(
            r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
            r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}",
            cfg["smartthings_device_id"],
        ):
            raise ValueError("smartthings_device_id is not a UUID.")
        cfg["smartthings_command_timeout_seconds"] = min(
            20.0,
            max(5.0, float(cfg.get("smartthings_command_timeout_seconds", 20.0))),
        )
        cfg["smartthings_auth_check_interval_seconds"] = min(
            3600.0,
            max(
                300.0,
                float(cfg.get("smartthings_auth_check_interval_seconds", 1800.0)),
            ),
        )
    MacOSBackend().parse_hotkey(str(cfg.get("hotkey","Ctrl+Cmd+P")))
    return cfg


def write_status(**kwargs):
    try:
        if "hdmi_connected" not in kwargs and _status_hdmi_connected is not None:
            kwargs["hdmi_connected"] = _status_hdmi_connected
        STATUS_FILE.write_text(json.dumps({
            "pid": os.getpid(), "timestamp": time.time(), **kwargs
        }, indent=2), encoding="utf-8")
    except OSError:
        pass


def write_volume_health(state, message, **details):
    temporary = HEALTH_FILE.with_name(f"{HEALTH_FILE.name}.{os.getpid()}.tmp")
    payload = {
        "pid": os.getpid(),
        "timestamp": time.time(),
        "volume_control_state": state,
        "volume_control_message": message,
        **details,
    }
    with _health_lock:
        try:
            temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(temporary, HEALTH_FILE)
        except OSError:
            pass
        finally:
            temporary.unlink(missing_ok=True)


def show_action_prompt(message, action_label, helper):
    if not helper.is_file():
        logger.error("Recovery helper is missing: %s", helper)
        return
    script = r'''
on run argv
    set actionLabel to item 2 of argv
    set reply to display dialog (item 1 of argv) with title "Samsung TV Picture Controller" buttons {"Later", actionLabel} default button actionLabel cancel button "Later" giving up after 60 with icon caution
    if gave up of reply is false and button returned of reply is actionLabel then
        do shell script "/usr/bin/open " & quoted form of item 3 of argv
    end if
end run
'''
    try:
        subprocess.run(
            [
                "/usr/bin/osascript", "-e", script,
                message, action_label, str(helper),
            ],
            capture_output=True,
            text=True,
            timeout=70,
            check=False,
        )
    except Exception as exc:
        logger.warning("Could not show recovery prompt: %r", exc)


def show_smartthings_auth_prompt():
    show_action_prompt(
        "SmartThings authorization needs renewal. Picture Off commands cannot run "
        "until you sign in again.",
        "Reauthorize",
        APP_DIR / "Reauthorize.command",
    )


def show_input_monitoring_prompt():
    show_action_prompt(
        "Volume-key monitoring could not start. Restore Input Monitoring access, "
        "then restart the controller.",
        "Repair Permission",
        APP_DIR / "RepairInputMonitoring.command",
    )


def show_audio_binding_prompt():
    show_action_prompt(
        "The current fixed-volume audio output does not match the TV saved by the "
        "controller. Confirm and bind the current TV output before volume keys can "
        "control it.",
        "Bind TV Output",
        APP_DIR / "BindAudioOutput.command",
    )


def display_is_explicitly_required() -> bool:
    try:
        p = subprocess.run(
            ["/usr/bin/pmset","-g","assertions"],
            capture_output=True, text=True, timeout=3, check=False
        )
    except Exception:
        return False
    if p.returncode != 0:
        return False
    wanted = {
        "PreventUserIdleDisplaySleep",
        "NoDisplaySleepAssertion",
        "InternalPreventDisplaySleep",
    }
    in_status = False
    for line in p.stdout.splitlines():
        s = line.strip()
        if s.startswith("Assertion status system-wide:"):
            in_status = True
            continue
        if in_status and s.startswith("Listed by owning process:"):
            break
        if not in_status:
            continue
        m = re.match(r"^([A-Za-z][A-Za-z0-9]+)\s+(\d+)\s*$", s)
        if m and m.group(1) in wanted and int(m.group(2)) > 0:
            return True
    return False


def windowserver_activity_is_hardware(output: str) -> bool:
    pattern = re.compile(
        r'^\s*pid\s+\d+\(WindowServer\):.*?'
        r'(\d+):([0-5]\d):([0-5]\d)\s+UserIsActive named:\s*"([^"]+)"'
    )
    latest_age = None
    latest_details = []
    for line in output.splitlines():
        match = pattern.match(line)
        if match:
            age = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + \
                int(match.group(3))
            if latest_age is None or age < latest_age:
                latest_age = age
                latest_details = [match.group(4)]
            elif age == latest_age:
                latest_details.append(match.group(4))
    if latest_age is None or latest_age > 2:
        return False
    return all(
        "serviceID:" in detail and "eventType:" in detail and
        " process:" not in detail
        for detail in latest_details
    )


def latest_pointer_activity_is_hardware() -> bool:
    try:
        completed = subprocess.run(
            ["/usr/bin/pmset", "-g", "assertions"],
            capture_output=True, text=True, timeout=1, check=False,
        )
    except Exception:
        return False
    return completed.returncode == 0 and \
        windowserver_activity_is_hardware(completed.stdout)


class TVClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self._tv = None
        self._lock = threading.Lock()

    def _new(self, pairing=False):
        return SamsungTVWS(
            host=self.cfg["tv_ip"], port=int(self.cfg["port"]),
            token_file=str(TOKEN_FILE),
            timeout=45.0 if pairing else float(self.cfg["socket_timeout_seconds"]),
            key_press_delay=float(self.cfg["key_press_delay_seconds"]),
            name=str(self.cfg["remote_name"])
        )

    def pair(self):
        if not hdmi_tv_connected(self.cfg):
            raise RuntimeError("Bound TV is not connected by HDMI")
        tv = self._new(pairing=True)
        try: tv.open()
        finally:
            try: tv.close()
            except Exception: pass

    def _reset(self):
        if self._tv:
            try: self._tv.close()
            except Exception: pass
        self._tv = None

    def send(self, key, *, plugin_guard=None):
        with self._lock:
            for attempt in range(1 if plugin_guard else 2):
                try:
                    if not hdmi_tv_connected(self.cfg):
                        logger.info("Skipped %s: bound TV is not connected by HDMI", key)
                        self._reset()
                        return False
                    if self._tv is None:
                        self._tv = self._new()
                        self._tv.open()
                    if not hdmi_tv_connected(self.cfg):
                        self._reset()
                        return False
                    if plugin_guard and not plugin_guard():
                        return False
                    self._tv.send_key(
                        key, key_press_delay=float(self.cfg["key_press_delay_seconds"])
                    )
                    logger.info("Sent %s", key)
                    return True
                except Exception as exc:
                    logger.warning("Send %s failed attempt %d: %r", key, attempt+1, exc)
                    self._reset()
                    if attempt == 0: time.sleep(0.15)
            return False

    def get_volume(self):
        # The Samsung LAN remote protocol can send volume keys but does not
        # expose the current volume. SmartThings supplies that state.
        return None

    def close(self):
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
    # Samsung's TV web plugin maps the Accessibility Mode button to
    # KEY_PICTURE_OFF/Click, then maps Click to this OCF pressAndRelease write.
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
        if method == "POST" and path.endswith("/commands") and not hdmi_tv_connected(self.cfg):
            raise RuntimeError("Bound TV is not connected by HDMI")
        if method == "POST" and getattr(self, "_plugin_guard", None) and not self._plugin_guard():
            raise RuntimeError("HubDeck gesture is no longer eligible")
        volume_guard = getattr(self, "_volume_command_guard", None)
        if method == "POST" and volume_guard is not None and not volume_guard():
            raise RuntimeError("Volume change no longer belongs to the active connection")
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

    def __init__(self, cfg):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._command_times = []
        self._authorization_required = False
        self._authorization_refresh_retry_at = 0.0

    def _acquire_process_lock(self, timeout):
        handle = SMARTTHINGS_LOCK_FILE.open("a+")
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    handle.close()
                    raise RuntimeError("Timed out waiting for another SmartThings operation.")
                time.sleep(0.1)

    @staticmethod
    def _is_auth_error(detail):
        detail = detail.lower()
        return any(marker in detail for marker in (
            "spawn open enoent",
            "invalid_grant",
            "refresh token",
            "401",
            "authorization requires user interaction",
        ))

    def authorization_required(self):
        return self._authorization_required

    def _credential_key(self):
        return f'{self.cfg["smartthings_profile"]}:api.smartthings.com'

    @staticmethod
    def _write_credentials(credentials):
        SMARTTHINGS_CREDENTIALS_FILE.parent.mkdir(parents=True, exist_ok=True)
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

    def _run(self, *args, timeout=None, allow_login=False, force_login=False,
             api_request=None):
        auth_message = (
            "SmartThings authorization requires user interaction; "
            "run Reauthorize.command."
        )
        if self._authorization_required and not allow_login:
            raise SmartThingsAuthRequired(auth_message)
        cli = Path(str(self.cfg["smartthings_cli"])).expanduser()
        if not cli.is_file() or not os.access(cli, os.X_OK):
            raise RuntimeError(f"SmartThings CLI is missing or not executable: {cli}")
        command = [
            str(cli), *args,
            "--profile", str(self.cfg["smartthings_profile"]),
            "--token", "",
            "--language", "NONE",
        ]
        environment = os.environ.copy()
        environment.pop("SMARTTHINGS_TOKEN", None)
        if not allow_login:
            no_browser_dir = Path(
                str(self.cfg["smartthings_no_browser_dir"])
            ).expanduser()
            if not no_browser_dir.is_dir():
                raise RuntimeError(
                    f"SmartThings noninteractive directory is missing: {no_browser_dir}"
                )
            # SmartThings CLI falls back to interactive OAuth by spawning the
            # macOS `open` executable. An intentionally empty PATH makes that
            # fallback fail immediately while normal token refresh stays usable.
            environment["PATH"] = str(no_browser_dir)
            environment["BROWSER"] = "none"
        command_timeout = (
            float(self.cfg["smartthings_command_timeout_seconds"])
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
                    return subprocess.run(
                        command,
                        capture_output=True,
                        text=True,
                        env=environment,
                        timeout=command_timeout,
                        check=False,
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
        finally:
            fcntl.flock(process_lock.fileno(), fcntl.LOCK_UN)
            process_lock.close()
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
                    "devices", str(self.cfg["smartthings_device_id"]), "--json"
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
            "devices", str(self.cfg["smartthings_device_id"]), "--json",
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
                if isinstance(capability, str):
                    capabilities.add(capability)
                elif isinstance(capability, dict):
                    capabilities.add(str(capability.get("id", "")))
            for category in component.get("categories", []):
                if isinstance(category, str):
                    categories.add(category)
                elif isinstance(category, dict):
                    categories.add(str(category.get("name", "")))
        required_capabilities = {
            self.EXECUTE_CAPABILITY,
            self.REMOTE_MARKER_CAPABILITY,
        }
        if self.cfg["enable_volume_control"]:
            required_capabilities.add(self.AUDIO_VOLUME_CAPABILITY)
        if not required_capabilities.issubset(capabilities):
            raise RuntimeError(
                "Selected device does not expose the required SmartThings TV controls."
            )
        if "Television" not in categories:
            raise RuntimeError("Selected SmartThings device is not a television.")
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
            urllib_parse.quote(str(self.cfg["smartthings_device_id"]), safe="")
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
            urllib_parse.quote(str(self.cfg["smartthings_device_id"]), safe="")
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
                if not current() or not hdmi_tv_connected(self.cfg):
                    return False
                self._volume_command_guard = current
                try:
                    self._ensure_command_budget(count)
                    self._send_volume_command(key, count)
                except Exception as exc:
                    # A partial receipt/timeout can mean some steps took effect.
                    # Never replay the POST or send the rest of this gesture.
                    logger.warning("Volume key batch not confirmed; not replaying: %s", exc)
                    return False
                finally:
                    self._volume_command_guard = None
            remaining -= count
        return True

    def read_cloud_volume(self):
        # The capability-specific GET returns the attribute's original timestamp.
        path = "/devices/{}/components/main/capabilities/audioVolume/status".format(
            urllib_parse.quote(str(self.cfg["smartthings_device_id"]), safe=""))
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
                device = "/devices/" + urllib_parse.quote(str(self.cfg["smartthings_device_id"]), safe="")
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
                    "devices:status", str(self.cfg["smartthings_device_id"]), "--json"
                )
                status = json.loads(output)
                return parse_volume_report(status["components"]["main"]["audioVolume"]["volume"])
            except Exception as exc:
                logger.warning("SmartThings volume query failed: %r", exc)
                return None

    def set_volume(self, value):
        return self.set_routed_volume(value, None)

    def set_routed_volume(self, value, route_guard):
        with self._lock:
            try:
                # Authentication and the shared client lock may delay an actual POST.
                # Recheck the playback route in _api_request, including an OAuth retry.
                self._volume_command_guard = route_guard
                if not hdmi_tv_connected(self.cfg):
                    logger.info("Skipped TV volume: bound TV is not connected by HDMI")
                    return False
                target = min(100, max(0, int(value)))
                self._ensure_command_budget(1)
                path = "/devices/{}/commands".format(
                    urllib_parse.quote(str(self.cfg["smartthings_device_id"]), safe="")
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
            finally:
                self._volume_command_guard = None

    def send(self, key):
        with self._lock:
            self.last_send_definitive_failure = False
            try:
                if not hdmi_tv_connected(self.cfg):
                    logger.info("Skipped %s: bound TV is not connected by HDMI", key)
                    return False
                if key == str(self.cfg["picture_off_key"]):
                    self._ensure_command_budget(1)
                    self._send_ocf_remote(key)
                elif key == str(self.cfg["wake_key"]):
                    self._ensure_command_budget(1)
                    self._send_ocf_remote(key)
                elif key in {"KEY_VOLUP", "KEY_VOLDOWN"}:
                    self._ensure_command_budget(1)
                    self._send_volume_command(key)
                else:
                    raise ValueError(f"Unsupported SmartThings action: {key}")
                return True
            except SmartThingsCommandRejected as exc:
                self.last_send_definitive_failure = True
                logger.warning("SmartThings action %s rejected: %s", key, exc)
                return False
            except Exception as exc:
                logger.warning("SmartThings action %s failed: %r", key, exc)
                return False

    def close(self):
        pass


def make_tv_client(cfg):
    if cfg["control_method"] == "smartthings":
        return SmartThingsTVClient(cfg)
    return TVClient(cfg)


class VolumeCoordinator:
    BUFFER_SECONDS = 0.35  # A quick manual tap sequence can have 200-300 ms gaps.
    MAX_KEY_BATCH_SECONDS = 1.0
    SLIDER_BUFFER_SECONDS = 0.2
    MAX_REPORT_AGE = 120.0
    FEEDBACK_SETTLE = 0.5
    FEEDBACK_MIN_INTERVAL = 15.0

    def __init__(self, cfg, tv, menu_dir=None, *, reader=None):
        self._reader = reader
        self._read_source = ""
        self._last_accepted_volume = None
        self.cfg = cfg
        self.tv = tv
        self._lock = threading.Lock()
        self._volume_ready = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._commands = queue.SimpleQueue()
        self._epoch = 0
        self._tv_volume = None
        # Do not use a previous session's estimate as a new keypress baseline.
        self._volume_as_of = time.time()
        self._volume_is_local = False
        self._inflight = None
        self._relative_delta = None
        self._feedback_due = self._feedback_not_before = 0.0
        self._feedback_state = ""
        self._volume_write_generation = 0
        self._dial_estimate = None
        self._dial_fence = 0.0
        self._dial_steps = []
        self._estimate_valid_until = 0.0
        self._buffer_start_volume = None
        self._buffer_deadline = 0.0
        self._buffer_route_guard = None
        self._key_batch_limit = 0.0
        self._menu_dir = menu_dir
        self._menu_hdmi_connected = hdmi_tv_connected(cfg)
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
            available = self._menu_hdmi_connected and supported and not auth_required and not self._stop.is_set()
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
                logger.warning("Could not publish menu volume status: %s", exc)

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
            epoch = self._epoch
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
        elif not hdmi_tv_connected(self.cfg):
            self.on_hdmi_disconnected()
            return
        with self._lock:
            if epoch != self._epoch or request.get("session") != self._menu_session:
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
            self._set_target_locked(target, None)

    def _set_target_locked(self, target, route_guard):
        notify = self._buffer_deadline == 0.0
        self._buffer_route_guard = route_guard
        self._relative_delta = self._buffer_start_volume = None
        self._tv_volume = target
        now = time.monotonic()
        self._key_batch_limit = 0.0
        self._buffer_deadline = now + self.SLIDER_BUFFER_SECONDS
        self._estimate_valid_until = now + 2 * float(self.cfg["tv_volume_refresh_seconds"])
        if notify:
            self._commands.put((self._epoch, "flush_volume"))

    def control_center_target(self, target, route_guard):
        # Core Audio cannot distinguish a driver reset to full scale from a
        # slider edit during a Control Center click. Drop it before it can
        # enter the shared write buffer or become the baseline for the next key.
        if target == 100:
            logger.info("Ignored Teams Control Center volume 100; use the TV menu or volume keys for maximum.")
            return
        if type(target) is not int or not 0 <= target < 100:
            return
        if (not callable(getattr(self.tv, "set_volume", None))
                or getattr(self.tv, "authorization_required", lambda: False)()
                or not hdmi_tv_connected(self.cfg) or not route_guard()):
            return
        with self._lock:
            if self._menu_hdmi_connected and not self._stop.is_set():
                self._set_target_locked(target, route_guard)
                logger.info("Control Center slider released: requested TV volume=%d", target)

    def on_hdmi_disconnected(self):
        with self._lock:
            self._menu_hdmi_connected = False
            self._dial_estimate = None
            self._dial_fence = time.time()
            self._dial_steps.clear()
            self._epoch += 1
            self._tv_volume = None
            self._volume_as_of = max(time.time(), self._volume_as_of)
            self._volume_is_local = False
            self._inflight = self._relative_delta = None
            self._buffer_route_guard = None
            self._feedback_state = ""
            self._feedback_due = 0.0
            self._last_accepted_volume = None
            self._buffer_start_volume = None
            self._buffer_deadline = 0.0
            self._estimate_valid_until = 0.0
            self._menu_completed_id = self._menu_request_id
            self._volume_ready.notify_all()
            while True:
                try:
                    self._commands.get_nowait()
                except queue.Empty:
                    break
        self._publish_menu_status()

    def on_hdmi_connected(self):
        with self._lock:
            if self._menu_hdmi_connected:
                return
            self._menu_hdmi_connected = True
            # An old slider release (or read request) must not cross a reconnect.
            self._menu_session = uuid.uuid4().hex
            self._menu_request_id = self._menu_completed_id = ""
            self._volume_as_of = max(self._volume_as_of, time.time())
        self._publish_menu_status()

    def handle_key(
        self, direction, system_is_max=False, system_is_adjustable=True, route_guard=None
    ):
        if not hdmi_tv_connected(self.cfg):
            self.on_hdmi_disconnected()
            return False
        if getattr(self.tv, "authorization_required", lambda: False)():
            return False
        if direction == "up":
            if not system_is_max:
                return False
            with self._lock:
                if not self._has_key_baseline():
                    self._buffer_route_guard = route_guard
                    self._queue_relative_locked(1)
                    return True
                if self._tv_volume >= 100:
                    return True
                self._buffer_route_guard = route_guard
                notify = self._buffer_deadline == 0.0
                if notify:
                    self._buffer_start_volume = self._tv_volume
                self._tv_volume += 1
                now = time.monotonic()
                self._extend_key_batch_locked(now)
                self._estimate_valid_until = now + max(
                    5.0, float(self.cfg["tv_volume_refresh_seconds"]) * 2
                )
                epoch = self._epoch
            if notify:
                self._commands.put((epoch, "flush_volume"))
            return True

        floor = int(self.cfg["tv_volume_floor"]) if system_is_adjustable else 0
        with self._lock:
            if not self._has_key_baseline():
                if not system_is_adjustable or (self._relative_delta or 0) > 0:
                    self._buffer_route_guard = route_guard
                    self._queue_relative_locked(-1)
                    return True
                return False
            if self._tv_volume <= floor:
                return False
            self._buffer_route_guard = route_guard
            notify = self._buffer_deadline == 0.0
            if notify:
                self._buffer_start_volume = self._tv_volume
            self._tv_volume -= 1
            now = time.monotonic()
            self._extend_key_batch_locked(now)
            self._estimate_valid_until = now + max(
                5.0, float(self.cfg["tv_volume_refresh_seconds"]) * 2
            )
            epoch = self._epoch
        if notify:
            self._commands.put((epoch, "flush_volume"))
        return True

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
            return self._epoch, self._volume_write_generation + int(self._inflight == "relative")

    def plugin_level_after(self, marker, timeout=1.2):
        """Wait briefly for the existing readback path to confirm the level."""
        epoch, generation = marker

        def confirmed():
            return (self._volume_write_generation > generation and not self._buffer_deadline
                    and not self._inflight and not self._volume_is_local
                    and type(self._tv_volume) is int and 0 <= self._tv_volume <= 100)

        with self._volume_ready:
            self._volume_ready.wait_for(
                lambda: epoch != self._epoch or self._stop.is_set() or confirmed(),
                timeout=timeout,
            )
            if epoch == self._epoch and not self._stop.is_set() and confirmed():
                return self._tv_volume
            return None

    def _queue_relative_locked(self, step):
        notify = self._buffer_deadline == 0.0
        self._relative_delta = (self._relative_delta or 0) + step
        self._extend_key_batch_locked(time.monotonic())
        if notify:
            self._commands.put((self._epoch, "flush_volume"))

    def _flush_volume_buffer(self, epoch):
        while not self._stop.is_set():
            with self._lock:
                if epoch != self._epoch:
                    return
            if not hdmi_tv_connected(self.cfg):
                self.on_hdmi_disconnected()
                return
            self._poll_menu_request()
            self._publish_menu_status()
            with self._lock:
                if epoch != self._epoch or not self._buffer_deadline:
                    return
                remaining = self._buffer_deadline - time.monotonic()
                if remaining <= 0:
                    target, start = self._tv_volume, self._buffer_start_volume
                    steps = self._relative_delta
                    route_guard, self._buffer_route_guard = self._buffer_route_guard, None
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
                if route_guard is not None and not route_guard():
                    logger.info("Skipped buffered TV volume change: Teams playback route changed")
                    return False
                if steps is not None:
                    self._poll_menu_request()  # A slider may supersede remaining chunks during I/O.
                with self._lock:
                    return (not self._stop.is_set() and self._menu_hdmi_connected and epoch == self._epoch
                            and not (steps is not None and self._buffer_deadline and self._relative_delta is None))

            verified_level = None
            try:
                if getattr(self.tv, "ip_mixer", False) is True:
                    success, verified_level = self.tv.commit(
                        target, start, steps, current, floor=0)
                elif steps is None:
                    guarded_set = getattr(self.tv, "set_routed_volume", None)
                    if route_guard is not None and callable(guarded_set):
                        success = current() and guarded_set(target, route_guard)
                    else:
                        success = current() and self.tv.set_volume(target)
                elif callable(getattr(self.tv, "send_volume_steps", None)):
                    success = self.tv.send_volume_steps(steps, current)
                else:
                    # LAN remotes expose only individual keys. Still cancel opposing
                    # steps locally and stop on disconnect, failure or a new slider target.
                    key = "KEY_VOLUP" if steps > 0 else "KEY_VOLDOWN"
                    success = all(current() and self.tv.send(key) for _ in range(min(100, abs(steps))))
            except Exception as exc:
                logger.warning("Volume write outcome unknown; not replaying: %s", exc)
                success = False
            with self._lock:
                if epoch != self._epoch:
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
                    logger.info("IP Remote confirmed TV volume: %d", verified_level)
                elif self._reader is not None:
                    self._feedback_due = time.monotonic() + self.FEEDBACK_SETTLE
                    self._feedback_state = "waiting"
                self._volume_ready.notify_all()
            self._publish_menu_status()
            return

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
        interval = float(self.cfg["tv_volume_refresh_seconds"])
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
                if (not busy and self._feedback_due
                        and now >= max(self._feedback_due, self._feedback_not_before)):
                    ticket = (self._epoch, self._volume_write_generation)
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
                    logger.warning("Volume readback failed: %s", type(exc).__name__)
                if ticket is not None:
                    with self._lock:
                        self._feedback_not_before = time.monotonic() + self.FEEDBACK_MIN_INTERVAL
                        if ticket == (self._epoch, self._volume_write_generation):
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
            epoch = self._epoch
            fence = self._volume_as_of
            write_generation = self._volume_write_generation
            if ticket is not None and ticket != (epoch, write_generation):
                return
            known = None if self._volume_is_local else (self._tv_volume, fence)
            last_set = self._last_accepted_volume
        if self._reader is None:
            report = self.tv.get_volume()
            source = "SmartThings"
        else:
            if not self._reader.allowed():
                return
            def still_current():
                with self._lock:
                    return (not self._stop.is_set() and epoch == self._epoch and fence == self._volume_as_of
                            and write_generation == self._volume_write_generation
                            and not self._inflight and not self._buffer_deadline)
            sample = self._reader.read(fence, demand, known=known, last_set=last_set, valid=still_current,
                                       after_write=ticket is not None, sync_remote=sync is not None,
                                       prefer_direct=bool(sync and sync[1] == "periodic"))
            if self._stop.is_set() or not self._reader.allowed():
                return
            report, source = (sample[:2], sample[2]) if sample else (None, "")
        with self._lock:
            now = time.time()
            if (epoch != self._epoch or self._inflight or self._buffer_deadline
                    or self._volume_write_generation != write_generation or self._volume_as_of != fence):
                return
            if (not sync and ticket is None and time.monotonic() < self._estimate_valid_until
                    and (not demand or not report or report[0] != self._tv_volume)):
                return
            if report is None:
                cached = getattr(self._reader, "last_cloud_sample", None)
                if (sync or ticket) and isinstance(cached, tuple):
                    logger.info("Volume sync (%s): no fresh reading; last SmartThings level=%d age=%.0fs",
                                sync[1] if sync else "adjustment", cached[0], now - cached[1])
                elif sync and sync[1] == "connect":
                    logger.info("HDMI connection volume sync: no fresh report yet")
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
                self._volume_ready.notify_all()
                if ticket is not None:
                    logger.info("Keyboard/slider volume feedback: level=%d source=%s", value, source)
                if sync:
                    logger.info("Volume sync (%s): level=%d source=%s", sync[1], value, source)
                return True
            return False

    def _run(self):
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
                    self.cfg["tv_volume_refresh_seconds"]
                )
                self._publish_menu_status()
            if self._stop.is_set():
                break
            try:
                epoch, command = self._commands.get(timeout=0.1)
            except queue.Empty:
                continue
            with self._lock:
                if epoch != self._epoch:
                    continue
            if command == "flush_volume":
                self._flush_volume_buffer(epoch)

    def stop(self):
        self._stop.set()
        timeout = float(self.cfg.get("smartthings_command_timeout_seconds", 0.0)) + 1.0
        self._worker.join(timeout=max(1.0, timeout))
        if self._read_thread is not None:
            self._read_thread.join(timeout=7)
        self._publish_menu_status()


def consume_plugin_reload(cfg):
    """Keep a live Picture Off intent only for a deliberate, immediate plugin reload."""
    marker = APP_DIR / "hubdeck-plugin-reload.json"
    try:
        raw = marker.read_bytes()
        marker.unlink()
        request = json.loads(raw)
        prior = json.loads(STATUS_FILE.read_bytes())
        return (0 <= time.time() - request["at"] < 25
                and prior["pid"] == request["pid"]
                and prior["state"] in ("picture_off", "stopped")
                and cfg["tv_hdmi_edid_sha256"] == request["hdmi"]
                and hdmi_tv_connected(cfg))
    except (KeyError, OSError, ValueError, TypeError):
        return False


class Controller:
    def __init__(self, cfg, backend, *, volume_menu=False, resume_off=False):
        self.cfg = cfg
        self.backend = backend
        self.tv = make_tv_client(cfg)
        self.volume = None
        self._op_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._input_lock = threading.Lock()
        self._stop = threading.Event()
        self._auth_notice_sent = False
        self._auth_thread = None
        self._hid_input_ready = False
        self._hid_input_error = ""
        self._hid_permission_required = False
        self._hid_notice_sent = False
        self._binding_notice_uid = ""
        self._volume_health_signature = None
        self._volume_health_checked = 0.0
        self.picture_off = resume_off
        self.wake_not_before = time.monotonic() + cfg["wake_guard_ms"] / 1000 if resume_off else 0.0
        self.next_off_attempt = 0.0
        try:
            if REBIND_IDLE_GUARD_FILE.exists():
                self.next_off_attempt = float("inf")
                REBIND_IDLE_GUARD_FILE.unlink()
                logger.info("Deferred automatic Picture Off after HDMI rebind until local input")
        except OSError as exc:
            # A failed marker read must never make rebinding send an idle command.
            self.next_off_attempt = float("inf")
            logger.warning("Could not consume HDMI rebind idle guard: %s", exc)
        self.next_wake_attempt = 0.0
        self.off_retry_at = 0.0
        self.off_retry_count = 0
        self.off_retry_token = 0
        self.hotkey_input_suppress_until = 0.0
        self.pending_input_wake_at = 0.0
        self.pending_input_source = ""
        self.mouse_motion_last_time = 0.0
        self.mouse_motion_total = 0.0
        self._assert_cache = False
        self._assert_checked = 0.0
        self._hdmi_checked = 0.0
        self._hdmi_connected = None
        reader = None
        self.ip_remote = None
        volume_client = self.tv
        if volume_menu and (APP_DIR / "ip-remote.json").is_file():
            try:
                from samsung_ip_remote import configured, VolumeAdapter
                def remote_allowed():
                    return not self._stop.is_set() and not self.is_off() and hdmi_tv_connected(cfg)
                self.ip_remote = configured(APP_DIR, cfg, remote_allowed, logger)
                if self.ip_remote:
                    volume_client = VolumeAdapter(self.tv, self.ip_remote, logger)
            except (ImportError, ValueError, OSError) as exc:
                logger.warning("IP Remote unavailable (%s); using existing client", type(exc).__name__)
        if volume_menu:
            from volume_readback import VolumeReadback, helper_number
            child = [sys.executable, "-B", str(Path(__file__).resolve())]
            def allowed():
                return (not self._stop.is_set() and not self._op_lock.locked()
                        and not self.is_off() and hdmi_tv_connected(cfg))
            lan = cfg.get("volume_upnp_ip") or cfg.get("tv_ip")
            reader = VolumeReadback(
                (lambda: helper_number(child + ["--read-ddc-volume"], 6)) if cfg.get("volume_ddc", True) else None,
                (lambda: helper_number(child + ["--read-upnp-volume"], 6)) if lan and cfg.get("volume_upnp_udn") else None,
                getattr(self.tv, "read_cloud_volume", None), getattr(self.tv, "request_volume_refresh", None),
                allowed, self._stop, logger,
                ip_remote=self.ip_remote,
            )
        self.volume = (
            VolumeCoordinator(cfg, volume_client, APP_DIR if volume_menu else None, reader=reader)
            if cfg["enable_volume_control"] or volume_menu else None
        )
        self.backend.reset_input_baseline()
        self.update_volume_health(force=True)

    def start_authorization_monitor(self):
        if self.cfg["control_method"] != "smartthings":
            return
        self._auth_thread = threading.Thread(
            target=self._authorization_monitor,
            daemon=True,
            name="QN990F-SmartThingsAuth",
        )
        self._auth_thread.start()

    def _report_authorization_required(self):
        with self._state_lock:
            if self._auth_notice_sent:
                return
            self._auth_notice_sent = True
        logger.error("SmartThings authorization requires interactive sign-in")
        write_status(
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

    def _authorization_monitor(self):
        if self._stop.wait(5.0):
            return
        interval = float(self.cfg["smartthings_auth_check_interval_seconds"])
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

    def _report_auth_after_failure(self):
        if self.cfg["control_method"] == "smartthings" and \
           getattr(self.tv, "authorization_required", lambda: False)():
            self._report_authorization_required()
            return True
        return False

    def set_hid_input_state(self, ready, error="", notify=False, permission_required=False):
        self._hid_input_ready = bool(ready)
        self._hid_input_error = str(error)
        self._hid_permission_required = bool(permission_required) and not ready
        if ready:
            self._hid_notice_sent = False
        self.update_volume_health(force=True)
        if notify and self._hid_permission_required and not self._hid_notice_sent:
            self._hid_notice_sent = True
            threading.Thread(
                target=show_input_monitoring_prompt,
                daemon=True,
                name="QN990F-InputMonitoringPrompt",
            ).start()

    def _volume_output_state(self):
        return self.backend.output_route(self.cfg["tv_audio_output_uid"])

    def _teams_route_current(self, route):
        try:
            output = self._volume_output_state()[3]
            return bool(output and route and output.get("teams_route") == route)
        except RuntimeError:
            return False

    def _poll_teams_slider(self, now):
        slider = getattr(self.backend, "teams_slider", None)
        if not slider or not slider.listening or not (route := slider.route):
            return
        try:
            level = self.backend.teams_slider_level(route)
        except RuntimeError:
            level = None
        target = slider.sample(route, level, now)
        if target is not None:
            self.volume.control_center_target(target, lambda: self._teams_route_current(route))

    def update_volume_health(self, force=False):
        details = {}
        route = None
        if not self._hid_input_ready:
            state = "starting"
            if self._hid_input_error:
                state = "input_permission_required" if self._hid_permission_required else "error"
            message = self._hid_input_error or "Starting volume-key monitoring."
        elif not self.cfg["enable_volume_control"]:
            state = "disabled"
            message = "Integrated TV volume control is disabled; wheel wake is active."
        elif _status_hdmi_connected is False:
            state = "hdmi_disconnected"
            message = "Bound TV is not connected by HDMI; TV volume control is inactive."
        else:
            try:
                adjustable, _is_max, matches, output = self._volume_output_state()
            except RuntimeError as exc:
                state = "error"
                message = f"Could not identify the current audio output: {exc}"
            else:
                if adjustable:
                    state = "inactive_output"
                    message = "Current output is adjustable; only macOS volume is active."
                    self._binding_notice_uid = ""
                elif matches:
                    state = "ready"
                    message = f"TV volume is active for {output['name']}."
                    route = output.get("teams_route")
                    if route:
                        message = f"Teams is playing through {output['name']}; TV volume keys are active."
                        if (self.cfg["control_method"] == "smartthings"
                                and self.backend.teams_slider.listening):
                            message = f"Teams → {output['name']}: volume keys and Control Center slider (0–99%) active."
                    self._binding_notice_uid = ""
                else:
                    state = "binding_required"
                    message = (
                        f"Fixed-volume output {output['name']} is not the bound TV."
                    )
                    details = {
                        "current_audio_output": output["name"],
                        "current_audio_physical_uid": output["physical_uid"],
                    }
        slider = getattr(self.backend, "teams_slider", None)
        if slider:
            slider.arm(route if self.cfg["control_method"] == "smartthings" else None)
        signature = (state, message, tuple(sorted(details.items())))
        if force or signature != self._volume_health_signature:
            self._volume_health_signature = signature
            write_volume_health(state, message, **details)
        return state

    def _report_binding_required(self, output):
        current = output["physical_uid"]
        if current == self._binding_notice_uid:
            return
        self._binding_notice_uid = current
        threading.Thread(
            target=show_audio_binding_prompt,
            daemon=True,
            name="QN990F-AudioBindingPrompt",
        ).start()

    def handle_volume_key(self, direction, *, hubdeck=False):
        if self.volume is None or not self.cfg["enable_volume_control"]:
            return False
        slider = getattr(self.backend, "teams_slider", None)
        if slider:
            slider.cancel_key()
        output = None
        try:
            (
                system_is_adjustable,
                system_is_max,
                output_matches,
                output,
            ) = self._volume_output_state()
        except RuntimeError as exc:
            logger.warning("Could not identify the current audio output: %s", exc)
            self.update_volume_health(force=True)
            return False
        routed = False
        if not system_is_adjustable and output_matches:
            route = output.get("teams_route")
            def still_routed():
                if route:
                    return self._teams_route_current(route)
                try:
                    adjustable, _, matches, current = self._volume_output_state()
                    return bool(not adjustable and matches and not current.get("teams_route"))
                except RuntimeError:
                    return False
            routed = self.volume.handle_key(
                direction,
                system_is_max=system_is_max,
                system_is_adjustable=False,
                **({"route_guard": still_routed} if route or hubdeck else {}),
            )
        elif output is not None and not hubdeck:
            self._report_binding_required(output)
        self.update_volume_health()
        logger.info(
            "Volume routing decision: direction=%s system_volume_adjustable=%s "
            "system_volume_is_max=%s tv_output_matched=%s routed=%s",
            direction,
            system_is_adjustable,
            system_is_max,
            output_matches if not system_is_adjustable else False,
            routed,
        )
        return routed

    def process_hubdeck_keys(self):
        keys = getattr(self.backend, "hubdeck_keys", None)
        if keys is None:
            return
        for _ in range(8):
            try:
                at, direction = keys.get_nowait()
            except queue.Empty:
                break
            if time.monotonic() - at < .75:
                routed = self.handle_volume_key(direction, hubdeck=True)
                logger.info("HubDeck knob: direction=%s routed_to_tv=%s", direction, routed)

    def observe_native_hubdeck(self):
        marker = APP_DIR / "hubdeck-native-turns.enabled"
        while not self._stop.is_set():
            if marker.is_file():
                try:
                    from hubdeck_native import NativeTurns
                except ImportError:
                    logger.warning("HubDeck native observer not installed; rerun HubDeck Native setup.")
                    return
                def deliver(at, control, ticks):
                    if self._hdmi_connected is not True or self.is_off() or self._stop.is_set():
                        return
                    for _ in range(abs(ticks)):
                        self.backend._queue_hubdeck_key("up" if ticks > 0 else "down", at)
                    logger.info("HubDeck original binding: %s ticks=%+d", control, ticks)
                NativeTurns(APP_DIR.parent / "dev.hubdeck.app", marker, deliver, self._stop, logger).run()
                return
            self._stop.wait(5)

    def is_off(self):
        with self._state_lock: return self.picture_off

    def set_off(self, value):
        with self._state_lock: self.picture_off = value

    def _clear_pending_wake(self):
        with self._input_lock:
            self.pending_input_wake_at = 0.0
            self.pending_input_source = ""
            self.mouse_motion_last_time = 0.0
            self.mouse_motion_total = 0.0

    def blank(self, reason, force=False, retry_token=None):
        with self._op_lock:
            if retry_token is not None:
                with self._state_lock:
                    if (retry_token != self.off_retry_token or
                            self.off_retry_at <= 0.0 or
                            time.monotonic() < self.off_retry_at):
                        return False
                    self.off_retry_at = 0.0
            if self.is_off() and not force:
                return True
            if not self.tv.send(str(self.cfg["picture_off_key"])):
                if not hdmi_tv_connected(self.cfg):
                    self.next_off_attempt = float("inf")
                    write_status(running=True, state="hdmi_disconnected",
                                 last_action="blank_skipped", reason=reason,
                                 hdmi_connected=False)
                    return False
                if self.cfg["control_method"] == "lan":
                    self.next_off_attempt = time.monotonic() + 5
                else:
                    self.next_off_attempt = float("inf")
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
                    write_status(running=True,state="error",last_action="blank_failed",reason=reason,
                                 picture_confirmation=("rejected" if getattr(
                                     self.tv, "last_send_definitive_failure", False
                                 ) else "unknown"),off_retry_pending=retry_pending)
                return False

            self.backend.reset_input_baseline()
            self.wake_not_before = (
                time.monotonic() + int(self.cfg["wake_guard_ms"]) / 1000.0
            )
            self._clear_pending_wake()
            self.set_off(True)
            self.next_off_attempt = 0.0
            with self._state_lock:
                self.off_retry_at = 0.0
            logger.info("Picture Off request accepted (%s); physical panel unverified", reason)
            write_status(running=True,state="picture_off",last_action="blank",reason=reason,
                         picture_confirmation="unverified",off_retry_pending=False)
            return True

    def wake(self, reason, source=""):
        with self._op_lock:
            if not self.is_off(): return True
            now = time.monotonic()
            if reason == "input" and now < self.wake_not_before:
                logger.info("Input wake discarded by Picture Off guard source=%s", source)
                return False
            if now < self.next_wake_attempt: return False
            if not self.tv.send(str(self.cfg["wake_key"])):
                if not hdmi_tv_connected(self.cfg):
                    write_status(running=True, state="hdmi_disconnected",
                                 last_action="wake_skipped", reason=reason,
                                 hdmi_connected=False)
                    return False
                self.next_wake_attempt = now + 1
                if not self._report_auth_after_failure():
                    write_status(running=True,state="error",last_action="wake_failed",reason=reason)
                return False
            self.set_off(False)
            with self._state_lock:
                self.off_retry_at = 0.0
                self.off_retry_token += 1
            self._clear_pending_wake()
            self.next_wake_attempt = 0
            if source:
                logger.info("Picture wake (%s) source=%s", reason, source)
            else:
                logger.info("Picture wake (%s)", reason)
            write_status(
                running=True, state="awake", last_action="wake",
                reason=reason, source=source,
            )
            return True

    def handle_hotkey(self):
        now = time.monotonic()
        with self._input_lock:
            self.hotkey_input_suppress_until = now + 0.60
            if self.pending_input_source.startswith("keyboard:"):
                self.pending_input_wake_at = 0.0
                self.pending_input_source = ""
            self.mouse_motion_last_time = 0.0
            self.mouse_motion_total = 0.0
        if self.is_off():
            logger.info("Picture Off hotkey ignored: local off intent already active")
            return
        logger.info("Global hotkey action; local_picture_off=%s", self.is_off())
        with self._state_lock:
            self.off_retry_token += 1
            self.off_retry_at = 0.0
            self.off_retry_count = 0
        self.blank("hotkey")

    def _retry_rejected_hotkey(self, now):
        with self._state_lock:
            due = self.off_retry_at > 0.0 and now >= self.off_retry_at
            token = self.off_retry_token
        if due:
            logger.info("Retrying explicitly rejected Picture Off command")
            self.blank("hotkey_retry", force=True, retry_token=token)

    def _schedule_input_wake(self, source, delay_ms=None):
        now = time.monotonic()
        delay = (
            int(self.cfg["input_wake_debounce_ms"])
            if delay_ms is None else max(0, int(delay_ms))
        ) / 1000.0
        with self._input_lock:
            if now < self.hotkey_input_suppress_until and source.startswith("keyboard:"):
                logger.info("Input wake suppressed by hotkey source=%s", source)
                return
            with self._state_lock:
                self.off_retry_at = 0.0
                self.off_retry_token += 1
            due = now + delay
            pending_is_mouse = self.pending_input_source.startswith("mouse_move:")
            source_is_mouse = source.startswith("mouse_move:")
            replace = self.pending_input_wake_at <= 0.0
            if not replace and pending_is_mouse != source_is_mouse:
                replace = pending_is_mouse and not source_is_mouse
            elif not replace and pending_is_mouse == source_is_mouse:
                replace = due < self.pending_input_wake_at
            if replace:
                self.pending_input_wake_at = due
                self.pending_input_source = source
                logger.info("Input wake scheduled in %d ms source=%s", int(delay * 1000), source)

    def _qualify_input(self, event, now):
        kind = event.get("kind")
        if kind == "keyboard":
            return "keyboard:key_down"
        if kind == "mouse_button":
            return "mouse_button"
        if kind == "mouse_wheel":
            return "mouse_wheel"
        if kind != "mouse_move":
            return ""
        if not self.cfg["enable_mouse_move_wake"]:
            return ""

        dx = float(event.get("dx", 0.0))
        dy = float(event.get("dy", 0.0))
        amount = abs(dx) + abs(dy)
        if amount <= 0.0:
            return ""

        threshold = int(self.cfg["mouse_wake_threshold_counts"])
        if threshold <= 0:
            return f"mouse_move:dx={dx:g},dy={dy:g},sum={amount:g}"

        window = int(self.cfg["mouse_motion_window_ms"]) / 1000.0
        with self._input_lock:
            if (now - self.mouse_motion_last_time) <= window:
                total = self.mouse_motion_total + amount
            else:
                total = amount
            self.mouse_motion_last_time = now
            self.mouse_motion_total = total
            if total < threshold:
                return ""
            self.mouse_motion_last_time = 0.0
            self.mouse_motion_total = 0.0

        return (
            f"mouse_move:threshold={threshold},sum={total:g},"
            f"dx={dx:g},dy={dy:g}"
        )

    def handle_input(self, event):
        now = time.monotonic()
        off = self.is_off()
        if off and now < self.wake_not_before:
            return

        source = self._qualify_input(event, now)
        if not source:
            return

        if now >= self.hotkey_input_suppress_until:
            with self._state_lock:
                if self.off_retry_at > 0.0:
                    self.off_retry_at = 0.0
                    self.off_retry_token += 1
                    logger.info("Cancelled rejected Picture Off retry after hardware input")

        if not off:
            if self.next_off_attempt == float("inf") and \
               self._hdmi_connected is True and hdmi_tv_connected(self.cfg):
                self.next_off_attempt = 0.0
                logger.info("Picture Off eligibility rearmed by input source=%s", source)
            return

        if self._hdmi_connected is True and hdmi_tv_connected(self.cfg):
            delay_ms = 80 if event.get("kind") in {"mouse_button", "mouse_wheel"} else None
            self._schedule_input_wake(source, delay_ms=delay_ms)

    def _process_pending_wake(self, now):
        due = 0.0
        source = ""
        suppressed = False
        with self._input_lock:
            if self.pending_input_wake_at > 0.0 and now >= self.pending_input_wake_at:
                if now < self.hotkey_input_suppress_until and \
                   self.pending_input_source.startswith("keyboard:"):
                    suppressed = True
                else:
                    due = self.pending_input_wake_at
                    source = self.pending_input_source
                self.pending_input_wake_at = 0.0
                self.pending_input_source = ""
        if suppressed:
            logger.info("Pending input wake cancelled by hotkey")
        elif due > 0.0:
            if source.startswith("mouse_move:") and \
               not latest_pointer_activity_is_hardware():
                logger.info("Ignored unverified/non-hardware pointer wake source=%s", source)
            else:
                self.wake("input", source=source)

    def display_required(self):
        now = time.monotonic()
        if now - self._assert_checked >= 2:
            self._assert_checked = now
            self._assert_cache = display_is_explicitly_required()
        return self._assert_cache

    def check_hdmi_connection(self):
        global _status_hdmi_connected
        connected = hdmi_tv_connected(self.cfg)
        # A command guard can detect a brief disconnect between monitor polls.
        # Reconcile the menu on positive samples even when our cached state is unchanged.
        if connected and self.volume:
            self.volume.on_hdmi_connected()
        if connected == self._hdmi_connected:
            return connected
        self._hdmi_connected = connected
        _status_hdmi_connected = connected
        if not connected:
            with self._state_lock:
                self.off_retry_at = 0.0
                self.off_retry_token += 1
                self.picture_off = False
            self._clear_pending_wake()
            self.next_wake_attempt = 0.0
            self.next_off_attempt = float("inf")
            if self.volume:
                self.volume.on_hdmi_disconnected()
            logger.warning("Bound TV HDMI connection is unavailable; commands paused")
            write_status(running=True, state="hdmi_disconnected",
                         reason="bound_tv_hdmi_unavailable")
        else:
            logger.info("Bound TV HDMI connection restored")
            if self.is_off():
                write_status(running=True, state="picture_off", reason="plugin_reload",
                             picture_confirmation="unverified", off_retry_pending=False)
            else:
                write_status(running=True, state="awake", reason="bound_tv_hdmi_restored")
        self.update_volume_health(force=True)
        return connected

    def monitor(self):
        interval = int(self.cfg["poll_interval_ms"])/1000.0
        threshold = max(0.0,float(self.cfg["idle_minutes"]))*60.0
        next_slider_sample = 0.0
        while not self._stop.is_set():
            try:
                now = time.monotonic()
                if now - self._hdmi_checked >= 2.0:
                    self._hdmi_checked = now
                    self.check_hdmi_connection()
                if now - self._volume_health_checked >= 2.0:
                    self._volume_health_checked = now
                    self.update_volume_health()
                if now >= next_slider_sample:
                    next_slider_sample = now + .08
                    self._poll_teams_slider(now)
                self.process_hubdeck_keys()
                for event in self.backend.poll_input_events():
                    self.handle_input(event)
                if self._hdmi_connected is True:
                    self._retry_rejected_hotkey(now)
                    if self.is_off():
                        self._process_pending_wake(now)
                    else:
                        auto = bool(self.cfg["enable_idle_off"]) and threshold > 0
                        if auto and now >= self.next_off_attempt and \
                           self.backend.idle_seconds() >= threshold:
                            keep = bool(self.cfg["respect_display_required"]) and self.display_required()
                            if not keep:
                                self.blank("idle")
            except Exception as exc:
                logger.exception("Monitor error: %r", exc)
            self._stop.wait(interval)

    def stop(self):
        self._stop.set()
        if self._auth_thread:
            timeout = float(self.cfg["smartthings_command_timeout_seconds"]) + 1.0
            self._auth_thread.join(timeout=timeout)
        if self.volume:
            self.volume.stop()
        self.tv.close()


def acquire_lock():
    h = LOCK_FILE.open("a+")
    try:
        fcntl.flock(h.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        h.close()
        raise RuntimeError("Samsung TV Picture Controller is already running.")
    return h


def check_hotkey(cfg):
    b = MacOSBackend()
    try:
        b.register_hotkey(str(cfg["hotkey"]))
        b.pump_events(0.05)
        print(f"Hotkey {cfg['hotkey']} registration succeeded.")
        return 0
    except Exception as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        b.unregister_hotkey()


def check_volume_keys():
    backend = MacOSBackend()
    try:
        backend.register_volume_keys(lambda _direction: False, request_access=True)
        print("Direct HID input registration succeeded.")
        return 0
    except Exception as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        backend.unregister_volume_keys()


def register_direct_hid_input(
    backend, ctrl, stop, retry_delays=HID_START_RETRY_SECONDS
):
    attempts = len(retry_delays) + 1
    for attempt in range(attempts):
        if attempt and stop.wait(retry_delays[attempt - 1]):
            return
        try:
            backend.register_volume_keys(
                ctrl.handle_volume_key if ctrl.cfg["enable_volume_control"] else None,
                wheel_handler=lambda: ctrl.handle_input({"kind": "mouse_wheel"}),
            )
            if attempt:
                logger.info("Direct HID input recovered on attempt %d", attempt + 1)
            ctrl.set_hid_input_state(True)
            return
        except RuntimeError as exc:
            backend.unregister_volume_keys()
            access = getattr(backend, "input_monitoring_access", lambda: "unknown")()
            if access == "denied":
                logger.warning("Direct HID input permission is denied: %s", exc)
                ctrl.set_hid_input_state(False, str(exc), notify=True, permission_required=True)
                break
            if attempt + 1 < attempts:
                logger.warning(
                    "Direct HID input unavailable: %s Retrying in %.0f seconds.",
                    exc, retry_delays[attempt],
                )
            else:
                logger.warning(
                    "Direct HID input disabled after %d attempts: %s", attempts, exc
                )
                ctrl.set_hid_input_state(False, str(exc))
    # The menu slider does not require HID access; keep its worker available.


def run_daemon(cfg):
    backend = MacOSBackend()
    ctrl = None
    plugin = None
    console = None
    lock = None
    hid_thread = None
    stop = threading.Event()
    def stop_handler(_sig,_frame): stop.set()
    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)
    try:
        lock = acquire_lock()
        backend.register_hotkey(str(cfg["hotkey"]))
        try:
            output = backend.default_audio_output_info()
            logger.info(
                "Default audio output: name=%r manufacturer=%r uid=%r transport=%r",
                output["name"], output["manufacturer"], output["uid"],
                output["transport"],
            )
        except RuntimeError as exc:
            logger.warning("Could not identify the default audio output: %s", exc)
        ctrl = Controller(cfg, backend, volume_menu=True, resume_off=consume_plugin_reload(cfg))
        ctrl.start_authorization_monitor()
        if (APP_DIR / "remote_service.py").is_file():
            try:
                import remote_service
                console = remote_service.start(ctrl, cfg, APP_DIR, lambda: (
                    not ctrl._stop.is_set() and not ctrl.is_off() and hdmi_tv_connected(cfg)), logger)
            except Exception as exc:
                logger.warning("Controller console unavailable (%s)", type(exc).__name__)
        if (APP_DIR / "hubdeck-plugin.enabled").is_file():
            try:
                from hubdeck_tv.bridge import start
                plugin = start(ctrl, cfg, sys.modules[__name__], APP_DIR,
                               lambda: hdmi_tv_connected(cfg), ctrl.is_off, ctrl._op_lock)
            except Exception as exc:
                logger.warning("HubDeck plugin bridge unavailable: %s", type(exc).__name__)
        if cfg["enable_volume_control"]:
            threading.Thread(target=ctrl.observe_native_hubdeck, name="HubDeck-NativeTurns", daemon=True).start()
        hid_thread = threading.Thread(
            target=register_direct_hid_input,
            args=(backend, ctrl, stop),
            daemon=True,
            name="QN990F-HIDStartup",
        )
        hid_thread.start()
        write_status(
            running=True, state="picture_off" if ctrl.is_off() else "awake", hotkey=cfg["hotkey"],
            control_method=cfg["control_method"],
        )
        threading.Thread(target=ctrl.monitor, daemon=True, name="QN990F-IdleMonitor").start()
        while not stop.is_set():
            if backend.pump_events(0.10):
                logger.info("Global hotkey received")
                ctrl.handle_hotkey()
        return 0
    except Exception as exc:
        logger.exception("Controller stopped: %r", exc)
        write_status(running=False,state="error",error=str(exc))
        return 1
    finally:
        stop.set()
        if hid_thread:
            hid_thread.join(timeout=3.0)
        backend.unregister_volume_keys()
        for name, service in (("controller console", console), ("HubDeck bridge", plugin)):
            if service:
                try:
                    service.close()
                except Exception:
                    logger.exception("Could not close %s", name)
        if ctrl: ctrl.stop()
        backend.unregister_hotkey()
        if lock:
            try: fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            except Exception: pass
            lock.close()
        write_status(running=False,state="stopped")


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--pair",action="store_true")
    g.add_argument("--reauthorize",action="store_true")
    g.add_argument("--test",action="store_true")
    g.add_argument("--off",action="store_true")
    g.add_argument("--wake",action="store_true")
    g.add_argument("--check-hotkey",action="store_true")
    g.add_argument("--check-volume-keys",action="store_true")
    g.add_argument("--audio-output",action="store_true")
    g.add_argument("--hdmi-displays",action="store_true")
    g.add_argument("--read-ddc-volume", action="store_true")
    g.add_argument("--probe-volume", action="store_true",
                      help="Test all configured read paths; request one cloud refresh if stale (awake TV only)")
    g.add_argument("--read-upnp-volume", action="store_true")
    g.add_argument("--inspect-upnp", metavar="TV_IP")
    g.add_argument("--bind-volume-upnp", metavar="TV_IP", help="Confirm and save a LAN volume reader")
    ap.add_argument("--volume-description", metavar="URL", help="Device description URL for --inspect-upnp")
    g.add_argument("--input-access",action="store_true")
    g.add_argument("--request-input-access",action="store_true")
    g.add_argument("--idle",action="store_true")
    a = ap.parse_args()
    if a.hdmi_displays:
        try:
            print(json.dumps(available_hdmi_tv_bindings()))
            return 0
        except Exception as exc:
            print(f"Cannot inspect HDMI TVs: {exc}", file=sys.stderr)
            return 2
    if a.input_access or a.request_input_access:
        backend = MacOSBackend()
        access = (
            backend.request_input_monitoring_access()
            if a.request_input_access else backend.input_monitoring_access()
        )
        print(access)
        return 0 if access == "granted" else 1
    if a.audio_output:
        try:
            backend = MacOSBackend()
            output = backend.default_audio_output_info()
            adjustable, _is_max = backend.system_volume_state()
            output["adjustable"] = adjustable
            print(json.dumps(output))
            return 0
        except Exception as exc:
            print(f"Could not identify the default audio output: {exc}", file=sys.stderr)
            return 2
    try:
        cfg = load_config()
    except Exception as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if any((a.probe_volume, a.read_ddc_volume, a.read_upnp_volume, a.inspect_upnp, a.bind_volume_upnp)):
        from volume_readback import bind_upnp, probe_paths, upnp_volume, mac_ddc
        try:
            def allowed():
                state = json.loads(STATUS_FILE.read_text(encoding="utf-8-sig"))
                return bool(state.get("running") and state.get("state") == "awake" and hdmi_tv_connected(cfg))
            if not allowed():
                raise ValueError("Read deferred until the controller reports the bound HDMI TV awake")
            if a.bind_volume_upnp:
                if bind_upnp(CONFIG_FILE, a.bind_volume_upnp, a.volume_description or "", allowed):
                    print("LAN volume reader bound. Restart the controller when the picture is awake.")
                return 0
            if a.probe_volume:
                client = make_tv_client(cfg)
                try:
                    remote = None
                    if (APP_DIR / "ip-remote.json").is_file():
                        from samsung_ip_remote import configured
                        remote = configured(APP_DIR, cfg, allowed, logger)
                    result = probe_paths([sys.executable, "-B", str(Path(__file__).resolve())],
                                         client, allowed, logger, remote)
                    print(json.dumps(result))
                    return 0 if any(row.get("value") is not None for row in result.values()) else 7
                finally:
                    client.close()
            if a.read_ddc_volume:
                print(mac_ddc(cfg, available_hdmi_tv_bindings, APP_DIR))
            else:
                host = a.inspect_upnp or cfg.get("volume_upnp_ip") or cfg.get("tv_ip")
                description = (a.volume_description if a.inspect_upnp else None) or cfg.get("volume_upnp_description", "")
                value, udn, url = upnp_volume(host, description,
                                              "" if a.inspect_upnp else cfg.get("volume_upnp_udn", ""),
                                              inspect=bool(a.inspect_upnp))
                print(json.dumps({"value": value, "volume_upnp_ip": host, "volume_upnp_udn": udn,
                                  "volume_upnp_description": url}) if a.inspect_upnp else value)
            return 0
        except Exception as exc:
            print(f"Volume read unavailable: {exc}", file=sys.stderr)
            return 7

    if a.check_hotkey: return check_hotkey(cfg)
    if a.check_volume_keys: return check_volume_keys()
    if a.idle:
        print(f"{MacOSBackend().idle_seconds():.3f}")
        return 0

    tv = make_tv_client(cfg)
    if a.pair or a.reauthorize:
        if a.reauthorize and cfg["control_method"] != "smartthings":
            print("Reauthorization is only available in SmartThings mode.", file=sys.stderr)
            tv.close()
            return 2
        if cfg["control_method"] == "smartthings":
            print("Validating SmartThings cloud access...")
            print("A browser will open if SmartThings sign-in is required.")
        else:
            print(f"Connecting to Samsung TV at {cfg['tv_ip']}:{cfg['port']}...")
            print("If the TV asks whether to allow remote control, choose Allow.")
        try:
            label = tv.pair(force_login=True) if a.reauthorize else tv.pair()
            if cfg["control_method"] == "smartthings":
                print(f"SmartThings cloud access succeeded: {label}")
            else:
                print(f"Pairing succeeded. Token file: {TOKEN_FILE}")
            return 0
        except Exception as exc:
            action = "SmartThings validation" if cfg["control_method"] == "smartthings" else "Pairing"
            print(f"{action} failed: {exc}", file=sys.stderr)
            return 3
        finally: tv.close()

    if a.test:
        if cfg["control_method"] == "smartthings":
            print("Sending the SmartThings Accessibility Picture Off key.")
        else:
            print("Sending KEY_PICTURE_OFF.")
        print("The screen should go black for about 2 seconds.")
        if not tv.send(str(cfg["picture_off_key"])):
            tv.close(); return 4
        time.sleep(2)
        if cfg["control_method"] == "smartthings":
            print(f"Sending SmartThings wake key {cfg['wake_key']}...")
        else:
            print(f"Sending wake key {cfg['wake_key']}...")
        ok = tv.send(str(cfg["wake_key"]))
        tv.close()
        return 0 if ok else 5

    if a.off:
        ok = tv.send(str(cfg["picture_off_key"])); tv.close()
        return 0 if ok else 4
    if a.wake:
        ok = tv.send(str(cfg["wake_key"])); tv.close()
        return 0 if ok else 5

    tv.close()
    return run_daemon(cfg)

if __name__ == "__main__":
    raise SystemExit(main())
