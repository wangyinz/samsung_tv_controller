"""The test panel is a throwaway HTTPS endpoint on loopback. No TV is contacted."""
import contextlib
import http.client
import http.server
import io
import json
import logging
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "controller"))
import samsung_ip_remote as ip
import ip_remote_cli as cli
import remote_service as service


class Panel:
    def __init__(self):
        self.values = {"backlight": 11, "brightness": -1, "contrast": 22, "color": 21, "sharpness": 7,
                       "tint": 0, "volume": 12, "colorTone": "Cool", "mute": "muteOff", "gamma.BT1886": 1}
        self.calls, self.writes, self.refuse = [], [], {}
        self.ignore = False

    def rpc(self, method, params):
        self.calls.append(method)
        if method in self.refuse:
            raise ip.Rejected(self.refuse[method])
        if method == "getTVStates":
            return {"volume": self.values["volume"], "pictureMode": "StandardPC", "inputSource": "HDMI5"}
        if method == "getVideoStates":
            return {k: str(self.values[k]) for k in ip.VIDEO_FIELDS}
        if method == "getDeviceInformation":
            return {"modelID": "Test Panel", "FWVersion": "1"}
        if params:
            self.writes.append((method, params))
            if not self.ignore:
                self.values.update(params)
            return params  # May be a lying echo!
        name = "volume" if method == "directVolumeControl" else method.removesuffix("Control")
        if name not in self.values:
            raise ip.Rejected(-32601)
        return {name: self.values[name]}

    def call(self, method, params, *, allowed):
        if not allowed():
            raise ip.Unavailable("Guard refused")
        return self.rpc(method, params)


class TestRemote(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "test.json"
        self.panel = Panel()
        self.tv = ip.Remote(self.path, "binding", lambda: True, transport=self.panel)

    def test_inspect_has_no_side_effects_and_distinguishes_shadow_from_brightness(self):
        info = self.tv.inspect()
        self.assertEqual((info["shadowDetail"]["value"], info["brightness"]["value"]), (-1, 11))
        self.assertEqual(info["gammaBT1886"]["value"], 1)
        self.assertIn("error", info["peakBrightness"])
        self.assertFalse(self.panel.writes)
        self.assertNotIn("createAccessToken", self.panel.calls)

    def test_mappings_bounds_and_no_writes_at_limit(self):
        with patch.object(ip.time, "sleep"):
            self.assertEqual(self.tv.change("brightness", delta=70), 50)
            self.assertEqual(self.tv.change("brightness", delta=1), 50)
            self.assertEqual(self.tv.change("shadowDetail", delta=-3), -4)
            self.assertEqual(self.tv.change("colorTone", value="warm1"), "Warm1")
        self.assertEqual(self.panel.writes, [("backlightControl", {"backlight": 50}),
                                            ("brightnessControl", {"brightness": -4}),
                                            ("colorToneControl", {"colorTone": "Warm1"})])
        for name, value in (("contrast", 51), ("tint", -16), ("volume", True),
                            ("brightness", "3.14"), ("colorTone", "Unknown")):
            with self.assertRaises(ip.InvalidValue):
                self.tv.change(name, value=value)
        self.assertEqual(len(self.panel.writes), 3)

    def test_get_video_states_fallback_and_bad_scale(self):
        self.panel.refuse["contrastControl"] = -32601
        self.assertEqual(self.tv.get("contrast"), 22)
        self.panel.values["contrast"] = 80
        with self.assertRaises(ip.InvalidValue):
            self.tv.change("contrast", delta=-1)
        self.assertEqual(self.panel.writes, [])

    def test_hdmi_loss_after_read_cancels_the_write(self):
        self.tv.connected = lambda: not self.panel.calls
        with self.assertRaises(ip.Unavailable):
            self.tv.change("brightness", delta=-2)
        self.assertEqual(self.panel.writes, [])

    def test_volume_false_echo_does_not_replay_via_smartthings(self):
        self.panel.ignore = True
        primary = Mock()
        vol = ip.VolumeAdapter(primary, self.tv, logging.getLogger("test"))
        with patch.object(ip.time, "sleep"):
            self.assertFalse(vol.send_volume_steps(3, lambda: True))
        self.assertEqual(self.panel.writes, [("directVolumeControl", {"volume": 15})])
        self.assertEqual(primary.mock_calls, [])

    def test_mixer_recovers_via_primary_when_never_connected(self):
        primary = Mock()
        self.tv.get = Mock()
        self.tv.change = Mock(side_effect=ip.Unavailable("No connection"))
        volume = ip.VolumeAdapter(primary, self.tv, logging.getLogger("test"))
        guard = lambda: True
        self.assertTrue(volume.set_routed_volume(12, guard))
        primary.set_routed_volume.assert_called_once_with(12, guard)

    def test_old_or_wrong_pairing_is_never_reused(self):
        pair = ip.Pairing("192.168.1.40", 1516, "a"*64, "test-only", "A")
        pair.save(self.path)
        self.assertNotIn("test-only",repr(pair))
        self.assertEqual(ip.Pairing.load(self.path, "A"), pair)
        with self.assertRaises(ip.PairRequired):
            ip.Pairing.load(self.path,"B")
        for address in ("example.org", "127.0.0.1", "192.0.2.1", "239.255.255.250", "10.2.3.4:1516"):
            with self.assertRaises(ValueError):
                ip.Transport(address, 1516)
        cfg = {"control_method":"smartthings","smartthings_device_id":"tv1","tv_hdmi_edid_sha256":"a"*64}
        self.assertNotEqual(ip.binding_id(cfg), ip.binding_id(dict(cfg,smartthings_device_id="tv2")))
        self.assertNotEqual(ip.binding_id(cfg), ip.binding_id(dict(cfg,tv_hdmi_edid_sha256="b"*64)))

    def test_malformed_windows_binding_disables_optional_remote(self):
        ip.Pairing("10.0.0.15", 1516, "a"*64, "test-only", "old").save(self.path.parent / "ip-remote.json")
        for target in ([], "old", {"path": [], "manufacturer": 1, "product": 2}):
            with self.subTest(target=target), self.assertLogs("test", level="WARNING"):
                cfg = {"control_method": "lan", "tv_ip": "10.0.0.15", "hdmi_target": target}
                self.assertIsNone(ip.configured(self.path.parent, cfg, lambda: True, logging.getLogger("test")))

    def test_flat_auth_error_missing_and_wrong_reply_never_expose_raw_data(self):
        for raw, kind in (({"error":{"code":-32010,"message":"example-secret"}},ip.PairRequired),
                          ({"code":-32700,"message":"example-secret"},ip.PairRequired),
                          ({"id":4,"result":{"volume":10}},ip.RemoteError),
                          ({"id":1},ip.RemoteError),({"error":{"code":-32002}},ip.Rejected)):
            with self.assertRaises(kind) as failure:
                ip.decode(json.dumps(raw), True)
            self.assertNotIn("example-secret",str(failure.exception))

    def test_concurrent_cli_and_knob_adjustments_do_not_lose_steps(self):
        other = ip.Remote(self.path, "binding", lambda: True, transport=self.panel)
        seen = []
        tasks = [threading.Thread(target=lambda client=t: seen.append(client.change("brightness",delta=1)))
                 for t in (self.tv, other)]
        for t in tasks: t.start()
        for t in tasks: t.join(3)
        self.assertEqual(sorted(seen),[12,13])

    def test_partial_key_burst_is_not_retryable(self):
        self.panel.call = Mock(side_effect=[{},ip.Rejected(-32003)])
        with self.assertRaises(ip.Unconfirmed):
            self.tv.key("right", 3)
        self.assertEqual(self.panel.call.call_count,2)

    def test_failed_connection_backs_off_then_uses_ip_again(self):
        wire = Mock()
        self.tv._transport = wire
        wire.call.side_effect = [ip.Offline("unreachable"), {"backlight": 21}]
        with patch.object(ip.time, "monotonic", return_value=100):
            for _ in range(2):
                with self.assertRaises(ip.Offline):
                    self.tv.get("brightness")
            self.assertEqual(wire.call.call_count, 1)
        with patch.object(ip.time, "monotonic", return_value=116):
            self.assertEqual(self.tv.get("brightness"), 21)

    def test_remote_key_names_and_explicit_power(self):
        self.tv.key("down")
        self.tv.key("channelDown")
        self.tv.key("volumeDown")
        with self.assertRaises(ip.InvalidValue):
            self.tv.key("KEY_POWER")
        with patch("builtins.input",return_value="no"):
            self.assertEqual(cli.execute(self.tv,cli.commands().parse_args(["power","off"])),{"cancelled":True})
        self.assertEqual(self.panel.writes,[("remoteKeyControl",{"remoteKey":"cursorDn"}),
            ("channelUpDnControl",{"control":"channelDn"}),("volumeUpDnControl",{"control":"volumeDn"})])


class ManagementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = {"control_method": "smartthings", "smartthings_device_id": "our-tv",
                    "tv_hdmi_edid_sha256": "a"*64}
        self.ctrl = SimpleNamespace(ip_remote=None, volume=None, tv=Mock())
        self.svc = service.ControllerService(self.ctrl, self.cfg, self.root, lambda: True, logging.getLogger("test"))

    def test_controller_decides_endpoint_and_does_not_guess_or_reuse_after_rebind(self):
        self.assertEqual(self.svc.endpoint(), (None, None))
        with patch.object(ip, "HTTPSConnection", side_effect=AssertionError):
            with self.assertRaisesRegex(ip.RemoteError, "no local address"):
                self.svc.dispatch({"command": "pair"}, None)
            with self.assertRaisesRegex(ip.RemoteError, "without an address"):
                self.svc.dispatch({"command": "pair", "address": "192.168.1.12"}, None)
        self.cfg.update(volume_upnp_ip="10.0.0.11",volume_upnp_udn="uuid:confirmed")
        self.assertEqual(self.svc.endpoint(), ("10.0.0.11", 1516))
        ip.Pairing("10.0.0.15", 1515, "a"*64, "test-only", self.svc.binding).save(self.svc.pair_file)
        self.assertEqual(self.svc.endpoint(), ("10.0.0.15", 1515))
        self.svc.dispatch({"command":"address", "address":"10.0.0.18"},None)
        self.assertEqual(self.svc.endpoint(), ("10.0.0.18",1516))
        other = service.ControllerService(self.ctrl, dict(self.cfg,smartthings_device_id="other",
                                          volume_upnp_udn=""), self.root, lambda:True, logging.getLogger("test"))
        self.assertEqual(other.endpoint(), (None,None))

    def test_missing_daemon_cannot_fall_through_to_standalone_or_make_a_tv_connection(self):
        client = cli.make_remote(self.root)
        with patch.object(ip, "HTTPSConnection",side_effect=AssertionError), self.assertRaises(ip.RemoteError):
            cli.execute(client, cli.commands().parse_args(["pair"]))

    def test_console_rejects_nonlocal_session_address_before_connecting(self):
        path = self.root / service.SESSION
        for family, address in (("AF_UNIX", "relative.socket"), ("AF_PIPE", r"\\remote\pipe\daemon"),
                                ("AF_UNIX", ["192.168.1.40", 1516])):
            with self.subTest(family=family, address=address):
                path.write_text(json.dumps({"address": address, "key": "ab" * 32}))
                with patch.object(service, "FAMILY", family), patch.object(service, "Client") as connect:
                    with self.assertRaises(ip.RemoteError):
                        service.Console(self.root).request({"command": "status"}, None)
                    connect.assert_not_called()

    def test_ip_console_uses_running_service_and_controller_endpoint_without_address_prompt(self):
        self.cfg.update(control_method="lan",tv_ip="192.168.1.41")
        service_thread = service.ControllerService(self.ctrl,self.cfg,self.root,lambda:True,logging.getLogger("test"))
        service_thread.start()
        self.addCleanup(service_thread.close)
        wire = Mock()
        wire.call.side_effect = [("b"*64,"test-only"),{"volume":12},{"modelID":"Test TV"},{"volume":12}]
        def confirm(prompt):
            self.assertIn("approve this exact TV",prompt)
            return "yes"
        output = io.StringIO()
        with patch.object(ip,"Transport",return_value=wire) as transport, patch("builtins.input",side_effect=confirm), \
             contextlib.redirect_stdout(output):
            client = cli.make_remote(self.root)
            result = cli.execute(client,cli.commands().parse_args(["pair"]))
            self.assertTrue(result["paired"])
            self.assertEqual(transport.call_args_list[0].args,("192.168.1.41",1516))
            self.assertIsNotNone(self.ctrl.ip_remote)
            self.assertEqual(client.request({"command":"get","control":"volume"},None), {"volume":12})
            self.assertTrue(client.request({"command":"forget"},None)["forgotten"])
            self.assertIsNone(self.ctrl.ip_remote)
        self.assertNotIn("test-only",output.getvalue())
        self.assertFalse((self.root/"manual-ip-remote.json").exists())


@unittest.skipUnless(shutil.which("openssl"), "local TLS test requires openssl")
class RealHTTPSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cert, key = root / "cert.pem", root / "key.pem"
        subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-x509", "-days", "1",
                        "-subj", "/CN=SimulatedPanel", "-out", str(cert), "-keyout", str(key)],
                       check=True, capture_output=True, timeout=15)
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                panel = self.server.panel
                self.server.requests.append((self.path,body))
                params = dict(body.get("params",{}))
                if body["method"] == "createAccessToken" and "params" not in body:
                    result = {"AccessToken":"test-panel-token"}
                elif params.pop("AccessToken",None) == "test-panel-token":
                    result = panel.rpc(body["method"], params)
                else:
                    self.send_error(403)
                    return
                if self.server.drop_write and params:
                    self.close_connection = True
                    return
                raw = json.dumps({"jsonrpc":"2.0","id":body["id"],"result":result}).encode()
                self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        with patch("socket.getfqdn", return_value="localhost"):
            server = cls.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert,key)
        server.socket = ctx.wrap_socket(server.socket,server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
        thread.start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name)/"pair.json"
        self.server.panel, self.server.requests, self.server.drop_write = Panel(), [], False
        connection = http.client.HTTPSConnection
        def loopback(host,port,**kwargs):
            self.assertEqual((host,port),("192.168.1.41",1516))
            return connection(*self.server.server_address, **kwargs)
        transport = patch.object(ip,"HTTPSConnection",side_effect=loopback)
        transport.start()
        self.addCleanup(transport.stop)
        self.tv = ip.Remote(self.path, "tv", lambda: True)

    def pair(self):
        self.tv.pair("192.168.1.41", approve=lambda *args: True)

    def test_pair_reload_read_change_verify_and_reject_certificate_change_before_sending(self):
        self.pair()
        self.assertEqual(self.server.requests[0],("/",{"jsonrpc":"2.0","id":1,"method":"createAccessToken"}))
        tv = ip.Remote(self.path, "tv", lambda: True)
        self.assertEqual(tv.change("brightness", delta=2),13)
        self.assertEqual(self.server.panel.calls[-3:], ["backlightControl"]*3)
        count=len(self.server.requests)
        old = ip.Pairing.load(self.path,"tv")
        ip.Pairing(old.host,old.port,"b"*64,old.token,"tv").save(self.path)
        with self.assertRaises(ip.PairRequired):
            tv.get("brightness")
        self.assertEqual(len(self.server.requests),count)

    def test_declining_pair_does_not_replace_previous_pairing(self):
        self.path.write_bytes(b'{"old":true}')
        with self.assertRaises(ip.RemoteError):
            self.tv.pair("192.168.1.41",approve=lambda *args:False)
        self.assertEqual(self.path.read_bytes(),b'{"old":true}')

    def test_drop_after_write_is_ambiguous_and_must_not_replay(self):
        self.pair()
        self.server.drop_write = True
        primary = Mock()
        with self.assertLogs("volume-test",level="WARNING"):
            self.assertFalse(ip.VolumeAdapter(primary,self.tv,logging.getLogger("volume-test")).set_volume(9))
        self.assertEqual(self.server.panel.writes,[("directVolumeControl",{"volume":9})])
        self.assertFalse(primary.mock_calls)

    def test_command_line_pairing_status_and_get_do_not_print_token(self):
        stream = io.StringIO()
        with patch.object(cli,"make_remote",return_value=self.tv), patch("builtins.input",return_value="y"), \
                contextlib.redirect_stdout(stream):
            self.assertEqual(cli.main(["pair","192.168.1.41"]),0)
            self.assertEqual(cli.main(["get","shadowDetail"]),0)
            self.assertEqual(cli.main(["status","video"]),0)
        self.assertNotIn("test-panel-token",stream.getvalue())
        self.assertIn('"shadowDetail": -1',stream.getvalue())
