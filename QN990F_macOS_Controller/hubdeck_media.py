"""Decode only the software volume keys posted by HubDeck's Hotkey action."""
import ctypes as C
from pathlib import PurePath


def hubdeck_process(path):
    return PurePath(path).parts[-4:] == ("HubDeck.app", "Contents", "MacOS", "hubdeck")


def volume_downstroke(subtype, data):
    if subtype != 8 or (data >> 8) & 255 != 10:  # NX_SUBTYPE_AUX_CONTROL_BUTTONS, NX_KEYDOWN
        return None
    return {0: "up", 1: "down"}.get((data >> 16) & 65535)


class MediaKeyDecoder:
    """NSEvent exposes the media key's data1; CGEvent has no public equivalent."""
    def __init__(self):
        ptr = C.c_void_p
        self.appkit = C.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc = C.CDLL("/usr/lib/libobjc.A.dylib")
        objc.objc_getClass.argtypes = objc.sel_registerName.argtypes = [C.c_char_p]
        objc.objc_getClass.restype = objc.sel_registerName.restype = ptr
        self.event_class = objc.objc_getClass(b"NSEvent")
        self.event_sel, self.sub_sel, self.data_sel = [
            objc.sel_registerName(s) for s in (b"eventWithCGEvent:", b"subtype", b"data1")]
        msg = C.cast(objc.objc_msgSend, ptr).value
        self.event = C.CFUNCTYPE(ptr, ptr, ptr, ptr)(msg)
        self.subtype = C.CFUNCTYPE(C.c_short, ptr, ptr)(msg)
        self.data = C.CFUNCTYPE(C.c_long, ptr, ptr)(msg)
        self.push = objc.objc_autoreleasePoolPush
        self.push.argtypes, self.push.restype = [], ptr
        self.pop = objc.objc_autoreleasePoolPop
        self.pop.argtypes, self.pop.restype = [ptr], None

    def direction(self, cg_event):
        pool = self.push()
        try:
            event = self.event(self.event_class, self.event_sel, cg_event)
            if event and self.subtype(event, self.sub_sel) == 8:
                return volume_downstroke(8, self.data(event, self.data_sel))
        finally:
            self.pop(pool)
        return None
