"""Optional, explicit adjustments to one computer display, not the TV's settings."""
import ctypes as C
import math
import sys

from .protocol import DESKTOP
from .picture import Unsupported


def curve(base, levels):
    """Compose relative to the user's original calibration, never the last output."""
    output = []
    for channel, name in enumerate(("red", "green", "blue")):
        warm = levels.get("warmth", 0)
        tint = min(0, warm) if channel == 0 else min(0, -warm) if channel == 2 else 0
        gain = (1 + levels.get(name, 0) / 100) * (1 + tint / 100)
        bright, contrast = levels.get("brightness", 0) / 100, 1 + levels.get("contrast", 0) / 100
        gamma = 2 ** (-levels.get("gamma", 0) / 100)
        series = []
        for sample in base[channel]:
            y = (max(0, sample) ** gamma - .5) * contrast + .5
            y += bright * ((1 - y) if bright >= 0 else y)
            series.append(min(1., max(0., y * gain)))
        output.append(series)
    return output


def matches(a, b):
    return len(a[0]) == len(b[0]) and all(abs(x-y) <= .004 for c, d in zip(a, b) for x, y in zip(c, d))


class MacRamp:
    def __init__(self, config, api):
        displays = [d for d in api.available_hdmi_tv_bindings()
                    if d["edid_sha256"] == config["tv_hdmi_edid_sha256"]]
        if len(displays) != 1:
            raise Unsupported("TV display unavailable")
        target = tuple(displays[0][k] for k in ("vendor", "product", "serial"))
        matches = [i for i, ids in api._online_display_ids(with_ids=True) if ids == target]
        if len(matches) != 1:
            raise Unsupported("TV display is ambiguous")
        self.id = matches[0]
        cg = self.cg = C.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        u, ptr = C.c_uint32, C.POINTER(C.c_float)
        cg.CGDisplayGammaTableCapacity.argtypes = [u]
        cg.CGDisplayGammaTableCapacity.restype = u
        cg.CGGetDisplayTransferByTable.argtypes = [u, u, ptr, ptr, ptr, C.POINTER(u)]
        cg.CGSetDisplayTransferByTable.argtypes = [u, u, ptr, ptr, ptr]
        self.n = cg.CGDisplayGammaTableCapacity(self.id)
        # A physical mirror destination can still expose its own 1024-entry
        # table. Always use that destination ID; never substitute the main display.
        if not 2 <= self.n <= 65536:
            raise Unsupported("No TV color table")

    def read(self):
        values = [(C.c_float * self.n)() for _ in range(3)]
        n = C.c_uint32()
        if self.cg.CGGetDisplayTransferByTable(self.id, self.n, *values, C.byref(n)) or not 2 <= n.value <= self.n:
            raise Unsupported("Display curve unavailable")
        return [list(c[:n.value]) for c in values]

    def write(self, data):
        values = [(C.c_float * len(c))(*c) for c in data]
        if self.cg.CGSetDisplayTransferByTable(self.id, len(data[0]), *values):
            raise Unsupported("Display curve rejected")


class WindowsRamp:
    def __init__(self, config, api):
        self.id = api.bound_ddc_source(config)
        g = self.gdi = C.WinDLL("gdi32", use_last_error=True)
        g.CreateDCW.argtypes = [C.c_wchar_p, C.c_wchar_p, C.c_wchar_p, C.c_void_p]
        g.CreateDCW.restype = C.c_void_p
        g.GetDeviceGammaRamp.argtypes = g.SetDeviceGammaRamp.argtypes = [C.c_void_p, C.c_void_p]
        g.DeleteDC.argtypes = [C.c_void_p]

    def transfer(self, data=None):
        dc = self.gdi.CreateDCW("DISPLAY", self.id, None, None)
        if not dc:
            raise Unsupported("TV display unavailable")
        try:
            buf = ((C.c_ushort * 256) * 3)()
            if data is None:
                if not self.gdi.GetDeviceGammaRamp(dc, C.byref(buf)):
                    raise Unsupported("Display curve unavailable")
                return [[x / 65535 for x in c] for c in buf]
            for dest, src in zip(buf, data):
                dest[:] = [round(x * 65535) for x in src]
            if not self.gdi.SetDeviceGammaRamp(dc, C.byref(buf)):
                raise Unsupported("Display curve rejected")
        finally:
            self.gdi.DeleteDC(dc)

    read = write = transfer


class Desktop:
    def __init__(self, cfg, api):
        self.open = lambda: (MacRamp if sys.platform == "darwin" else WindowsRamp)(cfg, api)
        self.forget()

    def forget(self):
        self.base = self.last = self.display = None
        self.levels = {}

    def apply(self, name, ticks, allowed):
        display = self.open()
        current = display.read()
        if any(not all(math.isfinite(v) and 0 <= v <= 1 for v in c) or c[-1] < .3 for c in current):
            raise Unsupported("Unsupported display curve")
        if self.base is not None and (display.id != self.display or not matches(current, self.last)):
            self.forget()
            raise Unsupported("Display changed • try again")
        if name == "reset":
            if self.base is not None:
                if not allowed():
                    raise Unsupported("TV display changed")
                display.write(self.base)
                if not matches(display.read(), self.base):
                    raise Unsupported("Reset not confirmed")
            self.forget()
            return {"caption": "Computer picture neutral"}
        value = max(-35, min(35, self.levels.get(name, 0) + ticks))
        if ticks and value != self.levels.get(name, 0):
            levels = dict(self.levels, **{name: value})
            base = self.base or current
            target = curve(base, levels)
            if not allowed() or display.id != self.open().id:
                raise Unsupported("TV display changed")
            display.write(target)
            try:
                actual = display.read()
                if not matches(actual, target):
                    raise Unsupported("Curve not applied • check HDR")
            except Exception:
                if allowed() and display.id == self.open().id:
                    display.write(current)
                raise
            self.base, self.last, self.levels, self.display = base, actual, levels, display.id
        return {"caption": f"PC {DESKTOP[name]} {value:+d}", "value": (value + 35) / 70}
