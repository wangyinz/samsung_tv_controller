import copy
import importlib.util
import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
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

    def listen(self, events, *, slot_free=()):
        # Exercise the real read loop with a simulated local transport and clock.
        # No event is posted to HubDeck or to a real TV.
        clock = [10.]
        events = iter(events)
        class Timeout(Exception):
            pass
        def receive():
            elapsed, message = next(events)
            clock[0] += elapsed
            if message is None:
                raise Timeout()
            return json.dumps(message) if message else ""
        ws = mock.Mock()
        ws.recv.side_effect = receive
        transport = SimpleNamespace(WebSocket=lambda: ws, WebSocketTimeoutException=Timeout)
        sock = mock.MagicMock()
        sock.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 48888)
        observer = turns.NativeTurns(self.profiles.parent, None, self.deliver,
                                     SimpleNamespace(is_set=lambda: False), mock.Mock())
        observer.hub = self.profiles
        (observer.hub / "profiles").mkdir(exist_ok=True)
        (observer.hub / "profiles/profile1.json").write_bytes((self.profiles / "profile1.json").read_bytes())
        observer.mode = lambda: "stock-volume"
        fake_time = SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0])
        with mock.patch.object(turns, "websocket", transport), mock.patch.object(turns, "time", fake_time), \
             mock.patch.object(turns.socket, "create_connection", return_value=sock), \
             mock.patch.object(turns, "available_listener", side_effect=slot_free) as available:
            reconnect = observer._listen(47777, "test-only", "stock-volume")
        ws.close.assert_called_once()
        return reconnect, available

    def test_delayed_reply_after_hardware_reconnect_resumes_without_replaying_turns(self):
        def tick(n):
            return {"event": "input", "kind": "turn", "control": "dial", "value": n}
        reconnect, available = self.listen([
            (.01, self.state), (.1, tick(3)), (2.1, None), (.01, tick(5)), (.2, self.state),
            (.01, tick(4)), (.01, self.state), (.1, tick(-1)), (.01, self.state), (.01, "")])
        self.assertFalse(reconnect)
        available.assert_not_called()
        self.deliver.assert_called_once_with(mock.ANY, "dial", -1)

    def test_silent_socket_reconnects_once_another_client_leaves(self):
        reconnect, available = self.listen([(1., None)] * 15, slot_free=[False, True])
        self.assertTrue(reconnect)
        self.assertEqual(available.call_args_list, [mock.call(47777, 48888)] * 2)
        self.deliver.assert_not_called()

    def test_silent_socket_with_no_other_client_reconnects_after_grace(self):
        reconnect, available = self.listen([(1., None)] * 5, slot_free=[True])
        self.assertTrue(reconnect)
        available.assert_called_once_with(47777, 48888)
        self.deliver.assert_not_called()

    def test_stream_deck_child_can_coexist_but_unrelated_api_client_still_blocks(self):
        active = (b"p22\nR1\nchubdeck\nf5\nn127.0.0.1:47777\nTST=LISTEN\n"
                  b"f6\nn127.0.0.1:47777->127.0.0.1:48888\nTST=ESTABLISHED\n"
                  b"p33\nR22\ncnode\nf7\nn127.0.0.1:48888->127.0.0.1:47777\nTST=ESTABLISHED\n")
        plugin = self.profiles / "Library/Application Support/dev.hubdeck.app/plugins/example.sdPlugin"
        plugin.mkdir(parents=True)
        manifest = plugin / "manifest.json"
        manifest.write_text("{}")
        def lsof(args, **kwargs):
            output = f"p33\nfcwd\nn{plugin}\n".encode() if "cwd" in args else active
            return SimpleNamespace(returncode=0, stderr=b"", stdout=output)
        with mock.patch.object(turns.sys, "platform", "darwin"), mock.patch.object(Path, "home", return_value=self.profiles), \
             mock.patch.object(turns.subprocess, "run", side_effect=lsof):
            self.assertTrue(turns.available_listener(47777))
            manifest.unlink()
            self.assertFalse(turns.available_listener(47777))
            manifest.write_text("{}")
            active = active.replace(b"R22", b"R99")
            self.assertFalse(turns.available_listener(47777))
            active += b"p44\nR1\ncother\nf8\nn127.0.0.1:49999->127.0.0.1:47777\nTST=ESTABLISHED\n"
            self.assertFalse(turns.available_listener(47777))

    def test_macos_listener_check_excludes_both_ends_of_only_our_socket(self):
        active = (b"p11\ncpython3.12\nf4\nn127.0.0.1:48888->127.0.0.1:47777\nTST=ESTABLISHED\n"
                  b"p22\nchubdeck\nf5\nn127.0.0.1:47777\nTST=LISTEN\n"
                  b"f6\nn127.0.0.1:47777->127.0.0.1:48888\nTST=ESTABLISHED\n")
        result = SimpleNamespace(returncode=0, stderr=b"", stdout=active)
        with mock.patch.object(turns.sys, "platform", "darwin"), \
             mock.patch.object(turns.subprocess, "run", return_value=result):
            self.assertFalse(turns.available_listener(47777))
            self.assertTrue(turns.available_listener(47777, 48888))
            result.stdout += b"f9\nn127.0.0.1:47777->127.0.0.1:49999\nTST=ESTABLISHED\n"
            self.assertFalse(turns.available_listener(47777, 48888))
