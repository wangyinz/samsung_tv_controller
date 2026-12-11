"""Read the Teams playback route and recognize deliberate Control Center volume edits."""
import ctypes as C
import threading
import time


LOOPBACK_UID = "MSLoopbackDriverDevice_UID"
CONTROL_CENTER = b"/System/Library/CoreServices/ControlCenter.app/Contents/MacOS/ControlCenter"


def teams_bundle(bundle):
    bundle = bundle.lower()
    return any(bundle == root or bundle.startswith(root + ".")
               for root in ("com.microsoft.teams", "com.microsoft.teams2"))


def playback_device(backend, loopback, bound_uid, matches):
    """Only accept one unambiguous output from actively rendering Teams processes."""
    if not bound_uid:
        return None
    devices = set()
    try:
        for process in backend.audio_ids(1, "prs#", "glob"):
            if not backend.audio_uint(process, "piro"):
                continue
            if teams_bundle(backend.audio_string(process, "pbid")):
                outputs = backend.audio_ids(process, "pdv#", "outp")
                if not outputs:
                    return None
                devices.update(outputs)
        devices.discard(loopback)
        if len(devices) == 1:
            device = devices.pop()
            info = backend.audio_device_info(device)
            if matches(bound_uid, info["uid"]) and not backend.volume_scalars(device):
                return {**info, "teams_route": (loopback, device)}
    except RuntimeError:
        # Older macOS versions and processes disappearing mid-query give no proof.
        pass
    return None


class SliderGesture:
    """Emit one absolute level after a Control Center click/drag, never on attachment."""
    def __init__(self):
        self.lock = threading.Lock()
        self.route = self.level = self.start = self.released = None
        self.sample_at = self.ignore_until = 0.0
        self.listening = False

    def arm(self, route):
        with self.lock:
            if self.route != route:
                self.route = route
                self.level = self.start = self.released = None

    def cancel_key(self):
        with self.lock:
            self.start = self.released = None
            self.ignore_until = time.monotonic() + .45

    def click(self, down, ours, now):
        with self.lock:
            if down:
                self.released = None
                self.start = ((self.level, now) if ours and self.route and self.level is not None
                              and now >= self.ignore_until and now - self.sample_at < .5 else None)
            elif self.start is not None:
                if ours:
                    self.released = now
                else:
                    self.start = self.released = None

    def sample(self, route, level, now):
        with self.lock:
            if route != self.route or not route:
                return None
            self.level, self.sample_at = level, now
            if level is None:
                self.start = self.released = None
            if self.start is None or self.released is None or now - self.released < .15:
                return None
            old, began = self.start
            release_age = now - self.released
            self.start = self.released = None
            if release_age < 1 and now - began < 30 and level != old:
                return level
        return None


def watch_control_center(backend, run_loop, gesture, hubdeck_key=None):
    """Observe Control Center clicks and HubDeck's software media keys, never consume events."""
    cg, cf = backend.coregraphics, backend.corefoundation
    ptr, u32 = C.c_void_p, C.c_uint32
    callback_type = C.CFUNCTYPE(ptr, ptr, u32, ptr, ptr)
    cg.CGEventTapCreate.argtypes = [u32, u32, u32, C.c_uint64, callback_type, ptr]
    cg.CGEventTapCreate.restype = ptr
    cg.CGEventTapEnable.argtypes = [ptr, C.c_bool]
    cg.CGEventTapEnable.restype = None
    cg.CGEventGetIntegerValueField.argtypes = [ptr, u32]
    cg.CGEventGetIntegerValueField.restype = C.c_int64
    cf.CFMachPortCreateRunLoopSource.argtypes = [ptr, ptr, C.c_long]
    cf.CFMachPortCreateRunLoopSource.restype = ptr
    cf.CFRunLoopAddSource.argtypes = cf.CFRunLoopRemoveSource.argtypes = [ptr, ptr, ptr]
    cf.CFRunLoopAddSource.restype = cf.CFRunLoopRemoveSource.restype = None
    cf.CFMachPortInvalidate.argtypes = [ptr]
    cf.CFMachPortInvalidate.restype = None
    proc = C.CDLL("/usr/lib/libproc.dylib").proc_pidpath
    proc.argtypes = [C.c_int, ptr, u32]
    proc.restype = C.c_int
    decoder = None
    if hubdeck_key is not None:
        from hubdeck_media import MediaKeyDecoder, hubdeck_process
        decoder = MediaKeyDecoder()

    @callback_type
    def observe(proxy, kind, event, context):
        if kind in (0xfffffffe, 0xffffffff):  # timeout / disabled
            gesture.cancel_key()
            cg.CGEventTapEnable(tap, True)
        elif kind == 14 and decoder and event:  # NSEventTypeSystemDefined
            pid = cg.CGEventGetIntegerValueField(event, 41)  # event *source*, not target
            path = C.create_string_buffer(4096)
            if pid > 0 and proc(pid, path, len(path)) > 0 and hubdeck_process(path.value.decode(errors="replace")):
                direction = decoder.direction(event)
                if direction:
                    hubdeck_key(direction)
        elif kind in (1, 2) and gesture.route and event:
            pid = cg.CGEventGetIntegerValueField(event, 40)  # kCGEventTargetUnixProcessID
            path = C.create_string_buffer(4096)
            ours = pid > 0 and proc(pid, path, len(path)) > 0 and path.value == CONTROL_CENTER
            gesture.click(kind == 1, ours, time.monotonic())
        return event

    mask = (1 << 1) | (1 << 2) | ((1 << 14) if decoder else 0)
    tap = cg.CGEventTapCreate(2, 0, 1, mask, observe, None)
    if not tap:
        return None
    source = cf.CFMachPortCreateRunLoopSource(None, tap, 0)
    if not source:
        cf.CFRelease(tap)
        return None
    cf.CFRunLoopAddSource(run_loop, source, backend._run_loop_default_mode)
    gesture.listening = True

    def close():
        gesture.listening = False
        gesture.arm(None)
        cf.CFRunLoopRemoveSource(run_loop, source, backend._run_loop_default_mode)
        cf.CFMachPortInvalidate(tap)
        cf.CFRelease(source)
        cf.CFRelease(tap)
        # Keep the callback alive until the run-loop source has been removed.
        return observe
    return close
