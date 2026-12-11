import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import ctypes
import sys
import time

from test_controller import controller, FakeBackend
from test_volume_menu import load_definition, load_worker
from hubdeck_media import hubdeck_process, volume_downstroke

spec = importlib.util.spec_from_file_location("configure_hubdeck", Path(__file__).resolve().parents[2] / "HubDeck/configure.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class FakeProfiles:
    def __init__(self, controls):
        self.controls, self.writes = copy.deepcopy(controls), []

    def request(self, path):
        assert path == "profiles"
        return {"active": "p", "profiles": [{"id": "p", "name": "My deck"}]}

    def profile(self, pid):
        return {"controls": copy.deepcopy(self.controls)}

    def set(self, pid, ctl, binding):
        self.controls[ctl] = copy.deepcopy(binding)
        self.writes.append(ctl)


class HubDeckTests(unittest.TestCase):
    def test_repairing_knob_one_only_changes_active_profile_and_keeps_new_restore_point(self):
        original = {"action": "core.volume", "params": {"target": "system", "step": 2}}
        api = FakeProfiles({"knobs.0": original, "knobs.1": original, "faders.4": original})
        summary = {"active": "p", "profiles": [{"id": "other", "name": "Other"}, {"id": "p", "name": "Deck"}]}
        def active_only(pid):
            self.assertEqual(pid, "p")
            return {"controls": copy.deepcopy(api.controls)}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(api, "request", return_value=summary), \
                mock.patch.object(api, "profile", side_effect=active_only):
            backup = Path(d) / "restore.json"
            setup.configure(api, backup, "apply", control="Knob 1")
            edited = dict(original, params={"target": "system", "step": 4}, look={"label": "Kitchen"})
            api.controls["knobs.0"] = edited
            setup.configure(api, backup, "apply", control="Knob 1")
            self.assertEqual(api.controls["knobs.0"]["params"]["counterClockwise"], "VolumeDown")
            setup.configure(api, backup, "restore", control="Knob 1")
            self.assertEqual(api.controls["knobs.0"], edited)
            self.assertEqual(api.writes, ["knobs.0"] * 3)
            with self.assertRaisesRegex(ValueError, "Faders are not mapped"):
                setup.configure(api, backup, "apply", control="Fader 5")
            self.assertEqual(api.controls["faders.4"], original)

    def test_interactive_keeps_previewed_profile_if_active_profile_changes(self):
        original = {"action": "core.volume", "params": {"target": "system"}}
        api = FakeProfiles({"knobs.0": original})
        profiles = [{"id": "p", "name": "Deck"}, {"id": "q", "name": "Other"}]
        def snapshot(pid):
            self.assertEqual(pid, "p")
            return {"controls": copy.deepcopy(api.controls)}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(api, "profile", side_effect=snapshot), \
                mock.patch.object(api, "request", side_effect=[{"active": pid, "profiles": profiles}
                                                              for pid in ("p", "q", "q")]), \
                mock.patch("builtins.input", side_effect=["Knob 1", "A"]):
            setup.interactive(api, Path(d) / "backup.json")
            self.assertEqual(api.writes, ["knobs.0"])

    def test_migration_round_trip_only_rotary_master_bindings(self):
        vol = {"action": "core.volume", "params": {"target": "system"}}
        inputs = {"dial": {"action": "core.nowPlaying", "params": {"turn": "volume"},
                           "look": {"label": "Now playing"}, "accel": True},
                  "dial:double": {"action": "core.nowPlaying", "params": {"press": "next"}},
                  "knobs.1": vol, "faders.0": vol, "keys.0": vol, "knobs.2:hold": vol,
                  "rollers.1": {"action": "core.volume", "params": {"target": "app"}},
                  "dial.1": {"action": "core.nowPlaying", "params": {"turn": "tracks"}},
                  "dial.2": {"action": "core.nowPlaying", "params": {"turn": "volume", "player": "Spotify"}},
                  "knobs.0": {"action": "core.volume", "params": {"target": "mic"}}}
        api = FakeProfiles(inputs)
        with tempfile.TemporaryDirectory() as d:
            backup = Path(d) / "restore.json"
            self.assertEqual(setup.configure(api, backup, "preview"), 2)
            self.assertFalse(backup.exists())
            self.assertEqual(api.controls, inputs)
            self.assertEqual(setup.configure(api, backup, "apply"), 2)
            self.assertEqual(api.writes, ["dial", "knobs.1"])
            self.assertEqual(api.controls["dial"]["params"], {
                "clockwise": "VolumeUp", "counterClockwise": "VolumeDown", "keys": "PlayPause"})
            self.assertEqual(api.controls["knobs.1"]["params"]["keys"], "VolumeMute")
            self.assertEqual(api.controls["dial"]["look"]["image"], "cover")
            self.assertEqual(setup.configure(api, backup, "apply"), 0)
            api.controls["knobs.1"]["look"] = {"label": "My later edit"}
            self.assertEqual(setup.configure(api, backup, "restore"), 1)
            self.assertEqual(api.controls["dial"], inputs["dial"])
            self.assertEqual(api.controls["knobs.1"]["look"], {"label": "My later edit"})

    def test_only_hubdeck_media_downstrokes_are_routable(self):
        self.assertTrue(hubdeck_process("/Applications/HubDeck.app/Contents/MacOS/hubdeck"))
        for path in ("", "/some/path/hubdeck", "/Applications/Other.app/Contents/MacOS/hubdeck"):
            self.assertFalse(hubdeck_process(path))
        for subtype, data, direction in [(8, 0xa00, "up"), (8, 0x10a00, "down"),
                                         (8, 0x10b00, None), (8, 0x70a00, None), (1, 0xa00, None)]:
            self.assertEqual(volume_downstroke(subtype, data), direction)

    @unittest.skipUnless(sys.platform == "darwin", "requires AppKit")
    def test_native_events_used_by_hubdeck_without_posting_a_keystroke(self):
        from hubdeck_media import MediaKeyDecoder
        C = ctypes
        class Point(C.Structure):
            _fields_ = [("x", C.c_double), ("y", C.c_double)]
        decoder = MediaKeyDecoder()
        objc = C.CDLL("/usr/lib/libobjc.A.dylib")
        sel = objc.sel_registerName
        sel.restype, sel.argtypes = C.c_void_p, [C.c_char_p]
        addr = C.cast(objc.objc_msgSend, C.c_void_p).value
        new = C.CFUNCTYPE(C.c_void_p, C.c_void_p, C.c_void_p, C.c_ulong, Point, C.c_ulong,
                         C.c_double, C.c_long, C.c_void_p, C.c_short, C.c_long, C.c_long)(addr)
        cg_event = C.CFUNCTYPE(C.c_void_p, C.c_void_p, C.c_void_p)(addr)
        selector = sel(b"otherEventWithType:location:modifierFlags:timestamp:windowNumber:context:subtype:data1:data2:")
        pool = decoder.push()
        try:
            for data, direction in ((0xa00, "up"), (0x10a00, "down"), (0x10b00, None), (0x100a00, None)):
                event = new(decoder.event_class, selector, 14, Point(), 0, 0., 0, None, 8, data, -1)
                self.assertTrue(event)
                self.assertEqual(decoder.direction(cg_event(event, sel(b"CGEvent"))), direction)
        finally:
            decoder.pop(pool)

    def test_knob_uses_keyboard_policy_and_drops_expired_turns(self):
        b = FakeBackend()
        b.hubdeck_keys = controller.queue.Queue()
        c = controller.Controller.__new__(controller.Controller)
        c.backend = b
        now = controller.time.monotonic()
        for stamp, direction in [(now - 5, "up"), (now, "down"), (now, "up")]:
            b.hubdeck_keys.put((stamp, direction))
        c.handle_volume_key = mock.Mock(return_value=True)
        c.process_hubdeck_keys()
        self.assertEqual(c.handle_volume_key.call_args_list,
                         [mock.call("down", hubdeck=True), mock.call("up", hubdeck=True)])

    def test_windows_detents_take_one_path_at_system_ceiling_and_tv_floor(self):
        native_step, endpoint = mock.Mock(), mock.Mock()
        with mock.patch.dict(load_definition.__globals__, VK_VOLUME_UP=0xaf, VK_VOLUME_DOWN=0xae,
                             step_windows_volume_with_osd=native_step):
            keys = load_definition("Windows", "GlobalVolumeHotkeys")
        worker = load_worker("Windows")
        with mock.patch.object(controller.threading.Thread, "start"):
            tv = mock.Mock()
            tv.authorization_required.return_value = False
            volume = worker({"tv_volume_floor": 10, "tv_volume_refresh_seconds": 30}, tv)
        volume._tv_volume, volume._volume_as_of = 10, time.time()
        binding = setup.media_binding("dial", {"action": "core.volume", "params": {}})
        hotkeys = keys(volume.handle_key)
        def turn(which):
            vk = {"VolumeUp": 0xaf, "VolumeDown": 0xae}[binding["params"][which]]
            direction = next(direction for code, direction in keys.KEYS.values() if code == vk)
            hotkeys._route(direction, endpoint)
        endpoint.is_max.return_value = False
        turn("clockwise")
        self.assertEqual(volume._tv_volume, 10)
        endpoint.is_max.return_value = True
        turn("clockwise")
        self.assertEqual(volume._tv_volume, 11)
        turn("counterClockwise")
        self.assertEqual(volume._tv_volume, 10)
        turn("counterClockwise")
        self.assertEqual(native_step.call_args_list, [mock.call("up", endpoint), mock.call("down", endpoint)])
