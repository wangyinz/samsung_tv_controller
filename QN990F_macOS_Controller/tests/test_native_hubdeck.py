import copy
import importlib.util
import json
import tempfile
import time
from pathlib import Path
import unittest
from unittest import mock

from test_volume_menu import load_definition


def load(name):
    path = Path(__file__).resolve().parents[2] / "HubDeck" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


turns, setup = load("native_turns"), load("native_setup")


class StockHubDeckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profiles = Path(tmp.name)
        self.controls = {
            "dial": {"action": "core.nowPlaying", "params": {"turn": "volume", "player": "Music"}},
            "dial:hold": {"action": "core.nowPlaying", "params": {"press": "previous"}},
            "knobs.0": {"action": "core.volume", "params": {"target": "app"}},
            "knobs.1": {"action": "core.volume", "params": {"target": "system"}},
            "knobs.2": {"action": "core.hotkey", "params": {"clockwise": "VolumeUp"}},
            "faders.4": {"action": "core.volume", "params": {"target": "system"}}}
        self.write_profile()
        self.state = {"event": "state", "state": {"active": "profile1", "playing": False, "onboarded": True}}
        self.deliver = mock.Mock()

    def write_profile(self, pid="profile1"):
        (self.profiles / (pid + ".json")).write_text(json.dumps({"id": pid, "controls": self.controls}))

    def session(self, unassigned=None):
        s = turns.TurnSession(self.profiles, self.deliver, unassigned)
        self.assertTrue(s.request(10))
        s.receive(self.state, 10.01)
        return s

    def turn(self, s, control, when, value=1, kind="turn"):
        s.receive({"event": "input", "kind": kind, "control": control, "value": value}, when)

    def test_original_now_playing_and_system_rotary_only_never_absolute_or_press(self):
        s = self.session()
        for ctl, kind, val in [("dial", "turn", -2), ("knobs.1", "turn", 1),
                               ("knobs.0", "turn", 1), ("knobs.2", "turn", 1),
                               ("dial", "down", 1), ("dial:hold", "turn", 1),
                               ("faders.4", "slide", 100), ("faders.4", "turn", 1),
                               ("dial", "turn", True), ("dial", "turn", 100)]:
            self.turn(s, ctl, 10.1, val, kind)
        self.assertTrue(s.request(10.11))
        self.deliver.assert_not_called()
        s.receive(self.state, 10.2)
        self.assertEqual(self.deliver.call_args_list, [mock.call(10.1, "dial", -2), mock.call(10.1, "knobs.1", 1)])

    def test_profile_switch_rebind_game_preview_and_expired_turn_fail_closed(self):
        for case in ("profile", "rebind", "game", "preview", "late", "disconnect"):
            with self.subTest(case=case):
                self.write_profile()
                s = self.session()
                self.turn(s, "dial", 10.1)
                s.request(10.12)
                reply = copy.deepcopy(self.state)
                if case == "profile":
                    self.write_profile("other")
                    reply["state"]["active"] = "other"
                if case == "rebind":
                    d = self.profiles / "profile1.json"
                    obj = json.loads(d.read_text())
                    obj["controls"]["dial"]["params"]["turn"] = "seek"
                    d.write_text(json.dumps(obj))
                if case == "game":
                    reply["state"]["playing"] = True
                if case == "preview":
                    reply["state"]["trying"] = "draft"
                if case == "disconnect":
                    s = self.session()
                s.receive(reply, 11.1 if case == "late" else 10.2)
                self.deliver.assert_not_called()

    def test_turn_during_outstanding_state_request_requires_its_own_reply(self):
        s = self.session()
        self.assertTrue(s.request(13))
        self.turn(s, "dial", 13.01)
        self.assertFalse(s.request(13.02))
        s.receive(self.state, 13.05)
        self.deliver.assert_not_called()
        self.assertTrue(s.request(13.06))
        s.receive(self.state, 13.1)
        self.deliver.assert_called_once_with(13.01, "dial", 1)

    def test_windows_only_the_selected_unused_control_no_stock_mixer_doubling(self):
        s = self.session("knobs.3")
        for ctl in ("dial", "knobs.1", "knobs.3", "faders.4"):
            self.turn(s, ctl, 10.1)
        s.request(10.11)
        s.receive(self.state, 10.2)
        self.deliver.assert_called_once_with(10.1, "knobs.3", 1)
        self.turn(s, "knobs.3", 10.3)
        s.request(10.31)
        self.controls["knobs.3"] = {"action": "core.volume", "params": {"target": "system"}}
        self.write_profile()
        s.receive(self.state, 10.4)
        self.assertEqual(self.deliver.call_count, 1)

    def test_windows_unbound_steps_use_existing_audio_worker_without_synthetic_keys(self):
        endpoint = mock.Mock()
        with mock.patch.dict(load_definition.__globals__, VK_VOLUME_UP=0xaf, VK_VOLUME_DOWN=0xae,
                             WindowsEndpointVolume=lambda: endpoint):
            cls = load_definition("Windows", "GlobalVolumeHotkeys")
        worker = cls(mock.Mock())
        now = time.monotonic()
        worker.submit_native_turn(now - 3, "knobs.0", 3)
        worker.submit_native_turn(now, "knobs.0", -2)
        steps = []
        def route(d, dev):
            steps.append(d)
            if len(steps) == 2:
                worker._stop.set()
        worker._route = route
        worker._run_audio()
        self.assertEqual(steps, ["down", "down"])
        endpoint.close.assert_called_once()

    def test_setup_writes_to_controller_only_and_can_disable(self):
        (self.profiles / "QN990FController.py").write_text("def observe_native_hubdeck(): pass")
        original = (self.profiles / "profile1.json").read_bytes()
        setup.setup(self.profiles, setup.windows_control("Knob 2"))
        self.assertEqual((self.profiles / "hubdeck-native-turns.enabled").read_text().strip(), "knobs.1")
        setup.setup(self.profiles, "off")
        self.assertFalse((self.profiles / "hubdeck-native-turns.enabled").exists())
        self.assertEqual((self.profiles / "profile1.json").read_bytes(), original)
        with self.assertRaises(ValueError):
            setup.windows_control("Fader 5")
