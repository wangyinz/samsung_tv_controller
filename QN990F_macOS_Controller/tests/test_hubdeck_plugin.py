"""Exercise both controller policies with real HubDeck messages and simulated TV transports."""
import json
import logging
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree as ET

from test_volume_menu import ROOT, load_worker

sys.path.insert(0, str(ROOT / "HubDeck"))
sys.path.insert(0, str(ROOT / "controller"))
sys.path.insert(0, str(ROOT / "QN990F_macOS_Controller"))
import install_plugin
import native_turns
import volume_readback as vr
from SamsungTV import bridge, desktop, picture, plugin, protocol
import samsung_ip_remote as ip


def tick(action="picture", control="contrast", steps=1, ctx="knobs.1"):
    return plugin.decode(dict(action=action, event="dialRotate" if steps else "keyDown", context=ctx,
                              settings={"control": control}, ticks=steps))


class PluginTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.cfg = {"control_method": "smartthings", "smartthings_device_id": "test-tv"}
        self.ctrl = mock.Mock()
        self.ctrl.ip_remote = None
        self.tv = self.ctrl.tv
        self.tv._lock = threading.Lock()
        self.tv.REMOTE_RESOURCE = "/sec/tv/remotecontrol"
        self.tv._command_times = []
        self.connected, self.off = True, False
        self.api = SimpleNamespace(logger=logging.getLogger("hubdeck-plugin-test"))
        self.adapter = bridge.Bridge(self.ctrl, self.cfg, self.api, self.root, lambda: self.connected,
                                     lambda: self.off, threading.Lock())
        self.adapter.enabled.touch()

    def test_bound_panel_knobs_use_real_rpc_names_and_no_software_or_ddc_substitution(self):
        panel = {"backlight": 28, "brightness": -3, "contrast": 19, "sharpness": 2}
        wire = mock.Mock()
        def rpc(method, params, *, allowed):
            self.assertTrue(allowed())
            name = method.removesuffix("Control")
            if params:
                panel.update(params)
            return {name: panel[name]}
        wire.call.side_effect = rpc
        self.ctrl.ip_remote = ip.Remote(self.root / "panel.json", "test", self.adapter.connected, transport=wire)
        with mock.patch.object(bridge, "hardware", side_effect=AssertionError), \
             mock.patch.object(ip.time, "sleep"):
            for n, control in enumerate(("brightness", "contrast", "shadowDetail")):
                self.adapter.execute(tick("picture", control, 2, f"knobs.{n}"))
            self.assertEqual(panel, {"backlight": 30, "brightness": -1, "contrast": 21, "sharpness": 2})
            wire.call.reset_mock()
            self.assertIn("30",self.adapter.execute(tick("picture","brightness",0))["caption"])
            self.assertEqual(wire.call.call_count,1)
            self.assertIsNone(wire.call.call_args.args[1])
            wire.call.side_effect = ip.Rejected(-32002)
            with self.assertRaises(picture.Unsupported):
                self.adapter.execute(tick("picture","brightness",2))
        self.tv._run.assert_not_called()

    def test_ip_mode_does_not_apply_a_stale_preview(self):
        wire = mock.Mock()
        wire.call.side_effect = [{"colorTone": "Standard"}, {"colorTone": "Warm2"}]
        self.ctrl.ip_remote = ip.Remote(self.root / "panel.json", "test", self.adapter.connected, transport=wire)
        preview = self.adapter.execute(tick("ipMode", "colorTone", 1))
        self.assertIn("Warm1",preview["caption"])
        with self.assertRaises(ip.InvalidValue):
            self.adapter.execute(tick("ipMode", "colorTone", 0))
        self.assertTrue(all(call.args[1] is None for call in wire.call.call_args_list))
        self.tv._run.assert_not_called()

    def test_ip_remote_uncertain_write_never_replayed_over_cloud(self):
        self.ctrl.ip_remote = mock.Mock()
        self.ctrl.ip_remote.key.side_effect = ip.Unconfirmed("Outcome unknown")
        with self.assertRaises(ip.Unconfirmed):
            self.adapter.execute(tick("rocker","horizontal",-1))
        self.tv._run.assert_not_called()

    def test_unreachable_ip_uses_existing_hardware_and_then_recovers_on_same_knob(self):
        job = tick("picture", "brightness", -2)
        self.ctrl.ip_remote = mock.Mock()
        self.ctrl.ip_remote.change.side_effect = [ip.Offline("no IP"), 22]
        with mock.patch.object(bridge, "hardware", return_value={"caption":"Brightness 42 / 100"}) as hw:
            self.assertIn("42", self.adapter.execute(job)["caption"])
            self.assertIn("22", self.adapter.execute(job)["caption"])
            hw.assert_called_once()
            self.assertEqual(hw.call_args.args[3:5], ("brightness", -2))

    def test_auto_picture_uses_computer_only_when_the_setting_is_equivalent(self):
        self.ctrl.ip_remote = mock.Mock()
        self.ctrl.ip_remote.change.side_effect = ip.Offline("no TV")
        self.adapter.desktop = mock.Mock()
        self.adapter.desktop.apply.return_value = {"caption":"PC Contrast +2"}
        with mock.patch.object(bridge, "hardware", side_effect=picture.Unsupported("unavailable")):
            self.assertEqual(self.adapter.execute(dict(tick("picture","contrast",2), target="auto"))["caption"],"PC Contrast +2")
            self.assertEqual(self.adapter.desktop.apply.call_args.args[:2], ("contrast",2))
            with self.assertRaises(picture.Unsupported):
                self.adapter.execute(tick())
            with self.assertRaises(picture.Unsupported):
                self.adapter.execute(tick("picture","sharpness",1))
            self.adapter.desktop.apply.assert_called_once()

    def test_ip_only_reports_pairing_or_connection_failure_without_fallback(self):
        job = dict(tick(), target="ip")
        with mock.patch.object(bridge, "hardware") as hw, mock.patch.object(self.adapter.desktop,"apply") as pc:
            with self.assertRaisesRegex(picture.Unsupported, "IP Remote unpaired"):
                self.adapter.execute(job)
            self.ctrl.ip_remote = mock.Mock()
            self.ctrl.ip_remote.change.side_effect = ip.Offline("offline")
            with self.assertRaisesRegex(picture.Unsupported, "IP Remote unavailable"):
                self.adapter.execute(job)
            hw.assert_not_called()
            pc.assert_not_called()

    def test_picture_writes_are_never_replayed_after_ambiguous_outcome_or_loss_of_hdmi(self):
        self.ctrl.ip_remote = mock.Mock()
        self.ctrl.ip_remote.change.side_effect = ip.Unconfirmed("no response after write")
        with mock.patch.object(bridge, "hardware") as hw, mock.patch.object(self.adapter.desktop,"apply") as pc:
            with self.assertRaises(ip.Unconfirmed):
                self.adapter.execute(tick())
            hw.assert_not_called()
            self.ctrl.ip_remote.change.side_effect = ip.Offline("offline")
            hw.side_effect = picture.UnknownWrite("no DDC confirmation")
            with self.assertRaises(picture.UnknownWrite):
                self.adapter.execute(tick())
            def lost(*args):
                self.connected = False
                raise picture.Unsupported("offline")
            hw.side_effect = lost
            with self.assertRaises(picture.Unsupported):
                self.adapter.execute(tick())
            pc.assert_not_called()

    def test_mode_preview_stays_with_cloud_if_ip_recovers_and_never_cross_applies(self):
        self.ctrl.ip_remote = mock.Mock()
        self.ctrl.ip_remote.get.side_effect = [ip.Offline("offline"), "Standard"]
        group = {"supportedPictureModes":{"value":["Movie","Graphic"]}, "pictureMode":{"value":"Graphic"}}
        cloud = {"components":{"main":{"samsungvd.pictureMode":group}}}
        self.tv._run.return_value = json.dumps(cloud)
        self.assertIn("Movie",self.adapter.execute(tick("ipMode","picture",1))["caption"])
        self.adapter.execute(tick("ipMode","picture",0))
        self.ctrl.ip_remote.change.assert_not_called()
        writes = [c for c in self.tv._run.call_args_list if c.kwargs["api_request"][0]=="POST"]
        self.assertEqual(len(writes),1)
        self.assertEqual(writes[0].kwargs["api_request"][2]["commands"][0]["arguments"],["Movie"])
        self.assertIn("Movie",self.adapter.execute(tick("mode","picture",1))["caption"])
        self.ctrl.ip_remote.change.side_effect = ip.Offline("offline")
        self.tv._run.reset_mock()
        self.assertIn("preview again",self.adapter.execute(tick("mode","picture",0))["caption"])
        self.tv._run.assert_not_called()

    def test_upgrade_refreshes_only_the_existing_enabled_plugin_in_place(self):
        hub, app = self.root / "hub", self.root / "app"
        app.mkdir()
        hub.mkdir()
        (app / "QN990FController.py").write_text("from hubdeck_tv.bridge import start")
        self.assertIsNone(install_plugin.install(app,hub,False,upgrade_existing=True))
        dest = install_plugin.install(app,hub,False)
        old_id = json.loads((dest / "manifest.json").read_text())["id"]
        (dest/"manifest.json").write_text("{}")
        self.assertEqual(dest,install_plugin.install(app,hub,False,upgrade_existing=True))
        self.assertEqual(json.loads((dest / "manifest.json").read_text())["id"], old_id)
        self.assertEqual(list((hub/"plugins").iterdir()), [dest])
        (app / "hubdeck-plugin.enabled").unlink()
        self.assertIsNone(install_plugin.install(app,hub,False,upgrade_existing=True))
        self.assertFalse((app / "hubdeck-plugin.enabled").exists())

    def test_both_workers_rebase_a_key_burst_on_the_panel_not_a_stale_cloud_value(self):
        for platform, live, expected in (("macOS", 9, 7), ("Windows", 11, 10), ("Windows", 8, 8)):
            with self.subTest(platform=platform,live=live):
                wire = mock.Mock()
                panel = [live]
                def rpc(method, params, *, allowed):
                    self.assertTrue(allowed())
                    self.assertEqual(method, "directVolumeControl")
                    if params:
                        panel[0] = params["volume"]
                    return {"volume": panel[0]}
                wire.call.side_effect = rpc
                remote = ip.Remote(self.root/"panel.json","test",lambda: True,transport=wire)
                mixer = ip.VolumeAdapter(self.tv,remote,self.api.logger)
                worker = load_worker(platform)
                with mock.patch.object(threading.Thread, "start"), mock.patch.object(ip.time, "sleep"):
                    v = worker({"tv_volume_refresh_seconds":30,"tv_volume_floor":10},mixer)
                    v._tv_volume, v._volume_as_of = 17, time.time()
                    for _ in range(2):
                        self.assertTrue(v.handle_key("down"))
                    v._buffer_deadline = time.monotonic() - 1
                    v._flush_volume_buffer(0)
                    self.assertEqual((panel[0], v._tv_volume, v._read_source), (expected, expected, "IP Remote"))
                    self.assertEqual(sum(bool(c.args[1]) for c in wire.call.call_args_list), int(expected != live))
                    self.assertFalse(v._volume_is_local)
                    v._stop.set()
        self.tv.set_volume.assert_not_called()

    def test_both_packages_use_controller_runtime_and_leave_profiles_untouched(self):
        for windows in (False, True):
            with self.subTest(windows=windows):
                base = self.root / str(windows)
                app, hub = base / "app", base / "HubDeck"
                app.mkdir(parents=True)
                (hub / "profiles").mkdir(parents=True)
                (hub / "profiles/music.json").write_bytes(b'{"dial":"original"}')
                (app / "QN990FController.py").write_text("from hubdeck_tv.bridge import start")
                dest = install_plugin.install(app, hub, windows)
                install_plugin.install(app, hub, windows)
                m = json.loads((dest / "manifest.json").read_text())
                self.assertEqual(m["id"], protocol.PLUGIN_ID)
                self.assertEqual([x["id"] for x in m["actions"]], list(protocol.CATALOG))
                self.assertTrue(all(x["name"].startswith("Samsung ") for x in m["actions"]))
                self.assertEqual(m["actions"][0]["params"][1]["default"], "tv")
                self.assertFalse(any("slide" in x["inputs"] for x in m["actions"]))
                self.assertTrue((dest / ("launch.cmd" if windows else "launch")).exists())
                self.assertEqual((hub / "profiles/music.json").read_bytes(), b'{"dial":"original"}')
                self.assertFalse((dest / "bridge.py").exists())
                self.assertTrue((app / "hubdeck_tv/bridge.py").exists())

    def test_separate_rotaries_and_cancelled_turn_is_never_a_press(self):
        q = plugin.Gestures()
        q.add(tick("picture", "brightness", 4, "knobs.0"))
        q.add(tick("picture", "brightness", -1, "knobs.0"))
        q.add(tick("picture", "contrast", 1))
        q.add(tick("picture", "contrast", -1))
        q.add(tick("mode", "picture", 1, "knobs.2"))
        q.add(tick("mode", "picture", 0, "knobs.2"))
        self.assertEqual([(x["context"],x["ticks"]) for x in q.items],
                         [("knobs.0",3),("knobs.2",1),("knobs.2",0)])
        for kind in ("willAppear","keyUp","willDisappear","slide"):
            self.assertIsNone(plugin.decode(dict(event=kind, action="button", context="keys.0",
                                                 settings={"control":"blank"},value=100)))
        self.assertIsNone(tick("button","blank",3))
        self.assertIsNone(tick("rocker","horizontal",1,"faders.4"))
        self.assertIsNone(tick("button","KEY_POWER",0))

    def test_disappearing_control_drops_its_queued_turns_and_presses(self):
        q = plugin.Gestures()
        q.add(tick("mode", "picture", 1, "knobs.0"))
        q.add(tick("picture", "contrast", 1, "knobs.1"))
        q.add(tick("mode", "picture", 0, "knobs.0"))
        q.discard("knobs.0")
        self.assertEqual([job["context"] for job in q.items], ["knobs.1"])

    def test_real_mailbox_uses_live_connection_and_never_replays_or_leaks_credentials(self):
        self.adapter.thread.start()
        self.addCleanup(self.adapter.close)
        for _ in range(100):
            if (self.root / "plugin-session.json").exists():
                break
            time.sleep(.01)
        job = tick("rocker","horizontal", -3)
        response = plugin.request(self.root, job, threading.Event())
        self.assertIn("Left / right", response["caption"])
        self.tv._run.assert_called_once()
        method, path, payload = self.tv._run.call_args.kwargs["api_request"]
        self.assertEqual((method,path), ("POST","/devices/test-tv/commands"))
        self.assertEqual(len(payload["commands"]),3)
        self.assertEqual(payload["commands"][0]["arguments"][1]["x.com.samsung.tv.keyvalue"],"KEY_LEFT")
        self.assertFalse(any("test-tv" in f.read_text() for f in self.root.glob("*.json")))
        self.adapter.poll()
        self.tv._run.assert_called_once()
        self.assertIsNone(self.tv._plugin_guard)

    def test_mismatched_session_expired_or_out_of_order_request_cannot_blank(self):
        job = dict(tick("button","blank",0), id=uuid.uuid4().hex, session=self.adapter.session)
        self.adapter.last_stamp = job["at"] + .01
        for patch in ({"session":"old"},{"at":time.time()-10},{"at":time.time()+100},{}):
            protocol.write(self.root / "plugin-request.json",{**job,**patch})
            self.adapter.poll()
        self.ctrl.blank.assert_not_called()

    def test_press_and_hold_turn_can_share_one_clock_tick_without_replay(self):
        press = tick("picture", "brightness", 0, "knobs.0:hold")
        turn = tick("picture", "brightness", 1, "knobs.0:hold")
        self.assertIsNotNone(turn)
        stamp = time.time() + .01
        requests = [dict(job, at=stamp, session=self.adapter.session, id=uuid.uuid4().hex)
                    for job in (press, turn)]
        with mock.patch.object(self.adapter, "execute", return_value={"caption": "Brightness 21 · IP"}) as execute:
            for job in (*requests, *requests):
                protocol.write(self.root / "plugin-request.json", job)
                self.adapter.poll()
        self.assertEqual([call.args[0]["ticks"] for call in execute.call_args_list], [0, 1])

    def test_picture_feedback_uses_the_hardware_number_instead_of_a_percentage(self):
        job = tick("picture", "brightness", 1, "knobs.0")
        self.assertEqual(plugin.feedback_message(job, {"caption": "Brightness 21 · IP", "value": .42}),
                         {"event": "showFeedback", "caption": "Brightness 21 · IP"})

    def test_picture_click_switches_which_setting_a_later_turn_adjusts(self):
        clicks = plugin.PictureClicks()
        settings = {"control": "brightness", "clickControl": "contrast", "target": "ip", "step": 2}

        def job(kind, context="knobs.0", params=settings):
            event = dict(event=kind, context=context, action="picture", settings=params, ticks=1)
            result = plugin.decode(event)
            clicks.apply(event, result)
            return result["control"], result["ticks"], result["target"], result["step"]

        self.assertEqual(job("dialRotate"), ("brightness", 1, "ip", 2))
        self.assertEqual(job("keyDown"), ("contrast", 0, "ip", 2))
        self.assertEqual(job("dialRotate"), ("contrast", 1, "ip", 2))
        self.assertEqual(job("dialRotate", "knobs.1"), ("brightness", 1, "ip", 2))
        self.assertEqual(job("keyDown", "knobs.0:hold"), ("brightness", 0, "ip", 2))
        self.assertEqual(job("dialRotate"), ("contrast", 1, "ip", 2))
        self.assertEqual(job("keyDown"), ("brightness", 0, "ip", 2))
        self.assertEqual(job("dialRotate"), ("brightness", 1, "ip", 2))

        job("keyDown")
        clicks.reset("knobs.0")
        self.assertEqual(job("dialRotate"), ("brightness", 1, "ip", 2))
        for alternate in ("none", "brightness", "fake-control", []):
            self.assertEqual(job("keyDown", params=dict(settings, clickControl=alternate)),
                             ("brightness", 0, "ip", 2))
        self.assertEqual(job("keyDown", params={"control": "brightness"}),
                         ("brightness", 0, "tv", 1))

    def test_color_temperature_reads_and_moves_between_ip_presets(self):
        wire = mock.Mock()
        current = "Standard"

        def rpc(method, params, *, allowed):
            nonlocal current
            self.assertEqual(method, "colorToneControl")
            self.assertTrue(allowed())
            if params:
                current = params["colorTone"]
            return {"colorTone": current}

        wire.call.side_effect = rpc
        self.ctrl.ip_remote = ip.Remote(self.root / "panel.json", "test", self.adapter.connected, transport=wire)
        with mock.patch.object(bridge, "hardware") as hw, mock.patch.object(ip.time, "sleep"):
            self.assertEqual(self.adapter.execute(tick("picture", "colorTemperature", 0))["caption"],
                             "Color temperature Standard · IP")
            self.assertEqual(wire.call.call_count, 1)
            self.assertIsNone(wire.call.call_args.args[1])
            self.assertEqual(self.adapter.execute(tick("picture", "colorTemperature", 3))["caption"],
                             "Color temperature Warm2 · IP")
            self.assertEqual(current, "Warm2")
            self.adapter.execute(tick("picture", "colorTemperature", 1))
            self.assertEqual([args.args[1] for args in wire.call.call_args_list if args.args[1]],
                             [{"colorTone": "Warm2"}])
            current = "Custom"
            with self.assertRaisesRegex(picture.Unsupported, "preset unavailable"):
                self.adapter.execute(tick("picture", "colorTemperature", -1))
            self.assertEqual(current, "Custom")
            hw.assert_not_called()

    def test_color_temperature_falls_back_only_when_ip_write_can_be_excluded(self):
        self.ctrl.ip_remote = mock.Mock()
        self.ctrl.ip_remote.get.side_effect = ip.Offline("no IP")
        job = tick("picture", "colorTemperature", 1)
        with mock.patch.object(bridge, "hardware", return_value={"caption": "Color temperature 6500"}) as hw:
            self.assertEqual(self.adapter.execute(job)["caption"], "Color temperature 6500")
            hw.assert_called_once()
            with self.assertRaisesRegex(picture.Unsupported, "IP Remote unavailable"):
                self.adapter.execute(dict(job, target="ip"))
            self.ctrl.ip_remote.get.side_effect = None
            self.ctrl.ip_remote.get.return_value = "Standard"
            self.ctrl.ip_remote.change.side_effect = ip.Unconfirmed("not confirmed")
            with self.assertRaises(ip.Unconfirmed):
                self.adapter.execute(job)
            hw.assert_called_once()

    def test_picture_cycle_uses_every_catalog_control_in_numeric_slot_order(self):
        for windows in (True, False):
            manifest = protocol.manifest(windows)
            self.assertEqual(manifest["version"], "1.4.1")
            picture = next(action for action in manifest["actions"] if action["id"] == "picture")
            params = picture["params"]
            self.assertEqual([param["key"] for param in params[:3]], ["control", "target", "step"])
            self.assertEqual([param["label"] for param in params[3:]], [f"Cycle {n}" for n in range(2, 15)])
            for param in params[3:]:
                self.assertEqual(param["default"], "none")
                self.assertEqual(dict(param["options"]), {"none": "None", **protocol.HARDWARE})

        clicks = plugin.PictureClicks()
        ordered = list(protocol.HARDWARE)
        fields = [param["key"] for param in params[3:]]
        self.assertEqual(fields, ["clickControl", *[f"clickControl{n}" for n in range(2, 14)]])
        # Settings are a JSON object and need not preserve the manifest order.
        settings = dict(reversed(list(zip(fields, ordered[1:]))))
        settings.update(control=ordered[0], target="ip", step=3)

        def dispatch(kind):
            event = dict(event=kind, context="knobs.0", action="picture", settings=settings, ticks=-1)
            job = plugin.decode(event)
            clicks.apply(event, job)
            return job["control"], job["ticks"], job["target"], job["step"]

        self.assertEqual(dispatch("dialRotate"), (ordered[0], -1, "ip", 3))
        for control in ordered[1:] + ordered[:1]:
            self.assertEqual(dispatch("keyDown"), (control, 0, "ip", 3))
            self.assertEqual(dispatch("dialRotate"), (control, -1, "ip", 3))

        settings.clear()
        settings.update(control="brightness", clickControl="none", clickControl2="sharpness",
                        clickControl3="brightness", clickControl4="sharpness", clickControl9={},
                        clickControl10="color", clickControl13="power")
        self.assertEqual([dispatch("keyDown")[0] for _ in range(4)],
                         ["sharpness", "color", "brightness", "sharpness"])
        settings["clickControl2"] = "contrast"
        self.assertEqual(dispatch("dialRotate")[0], "brightness")
        self.assertEqual(dispatch("keyDown")[0], "contrast")

    def test_hubdeck_base_turn_uses_hold_mapping_until_release(self):
        held = plugin.HeldRotaries()
        press = dict(event="keyDown", context="knobs.0", action="picture",
                     settings={"control": "brightness"})
        hold = dict(event="keyDown", context="knobs.0:hold", action="picture",
                    settings={"control": "contrast", "target": "ip"})
        turn = dict(press, event="dialRotate", ticks=1)

        self.assertEqual(plugin.decode(held.route(press, 100))["control"], "brightness")
        held.route(hold, 101)
        self.assertEqual(plugin.decode(held.route(turn, 102))["control"], "contrast")
        self.assertEqual(plugin.decode(held.route(turn, 102))["target"], "ip")
        self.assertEqual(plugin.decode(held.route(dict(turn, context="knobs.1"), 102))["control"], "brightness")
        held.route(dict(event="keyUp", context="knobs.0"), 103)
        self.assertEqual(plugin.decode(held.route(turn, 104))["control"], "brightness")

        held.route(hold, 105)
        held.route(dict(event="willDisappear", context="knobs.0"), 106)
        self.assertEqual(plugin.decode(held.route(turn, 107))["control"], "brightness")
        held.route(hold, 108)
        self.assertEqual(plugin.decode(held.route(turn, 108 + held.MAX_HOLD_SECONDS))["control"], "brightness")

    def test_off_or_hdmi_lost_blocks_ordinary_gestures(self):
        for hdmi, off in ((False,False),(True,True)):
            self.connected, self.off = hdmi, off
            self.adapter.execute(tick("mode","picture",1))
            self.adapter.execute(tick("button","play",0))
            self.adapter.execute(tick("rocker","volume",2))
            self.adapter.execute(tick("picture","brightness",3))
        self.tv._run.assert_not_called()
        self.ctrl.volume.plugin_steps.assert_not_called()
        self.ctrl.wake.assert_not_called()

    def test_mode_preview_requires_press_and_revalidates_the_reported_list(self):
        group = {"supportedPictureModes":{"value":["Entertain","Game","Graphic"]},
                 "pictureMode":{"value":"Graphic"}}
        posts = []
        def cloud(*,api_request,timeout):
            if api_request[0] == "GET":
                return json.dumps({"components":{"main":{"samsungvd.pictureMode":group}}})
            posts.append(api_request[2]["commands"][0])
            return "{}"
        self.tv._run.side_effect = cloud
        self.assertIn("Entertain",self.adapter.execute(tick("mode","picture",1))["caption"])
        self.assertFalse(posts)
        group["supportedPictureModes"]["value"].remove("Entertain")
        self.adapter.execute(tick("mode","picture",0))
        self.assertFalse(posts)
        self.adapter.execute(tick("mode","picture",1))
        self.adapter.execute(tick("mode","picture",0))
        self.adapter.execute(tick("mode","picture",0))
        self.assertEqual([(x["command"], x["arguments"]) for x in posts],[("setPictureMode", ["Game"])])

    def test_mode_press_cannot_apply_preview_from_previous_control_appearance(self):
        group = {"supportedPictureModes": {"value": ["Game", "Graphic"]},
                 "pictureMode": {"value": "Graphic"}}
        self.tv._run.return_value = json.dumps(
            {"components": {"main": {"samsungvd.pictureMode": group}}}
        )
        old = dict(tick("mode", "picture", 1), view="0" * 32)
        new = dict(tick("mode", "picture", 0), view="1" * 32)
        self.assertEqual(self.adapter.execute(old)["caption"], "Press: Game")
        self.assertIn("Graphic", self.adapter.execute(new)["caption"])
        self.assertEqual([c.kwargs["api_request"][0] for c in self.tv._run.call_args_list],
                         ["GET", "GET"])

    def test_explicit_remote_dial_routes_relative_steps_to_each_platform_worker(self):
        self.tv.ip_mixer = True
        self.ctrl.ip_remote = self.tv
        self.tv.commit.return_value = (True, 0)
        for platform in ("macOS","Windows"):
            worker = load_worker(platform)
            with mock.patch.object(threading.Thread, "start"):
                v = worker({"tv_volume_refresh_seconds":30,"tv_volume_floor":10}, self.tv)
            self.ctrl.volume = v
            v._tv_volume = 15
            confirmed = v.plugin_level_after

            def readback(marker):
                self.assertFalse(self.adapter.lock.locked())
                self.assertEqual(v._relative_delta, -2)
                self.assertEqual(v._commands.qsize(),1)
                self.assertIsNone(confirmed(marker, timeout=0))  # A pending turn cannot use an old value.
                v._buffer_deadline = time.monotonic() - 1
                v._flush_volume_buffer(0)
                return confirmed(marker, timeout=0)

            with mock.patch.object(v, "plugin_level_after", side_effect=readback), \
                 mock.patch.dict(v._flush_volume_buffer.__globals__,
                                 hdmi_target_connected=lambda _: True, hdmi_tv_connected=lambda _: True):
                self.assertEqual(self.adapter.execute(tick("rocker","volume",-2))["caption"], "TV volume 0")
            v._stop.set()
            self.assertFalse(v.plugin_steps(1))
        self.assertEqual([call.args[2] for call in self.tv.commit.call_args_list], [-2, -2])

    def test_cloud_dial_releases_and_normal_clicks_send_one_mute(self):
        (self.root / "profiles").mkdir()
        protocol.write(self.root / "settings.json", {"active":"deck"})
        controls = {"knobs.2": {"action":protocol.PLUGIN_ID + "/rocker", "params":{"control":"volume"}},
                    "knobs.2:double": {"action":"core.audioDevice"}}
        protocol.write(self.root / "profiles/deck.json", {"controls":controls})
        taps = plugin.VolumeTaps(self.root)
        up = dict(context="knobs.2", action="rocker", event="keyUp")
        taps.observe(up, 1)
        self.assertFalse(list(taps.due(1.2)))
        tap, = taps.due(1.6)
        self.adapter.execute(plugin.decode(tap))
        cmd, = self.tv._run.call_args.kwargs["api_request"][2]["commands"]
        self.assertEqual(cmd["arguments"][1]["x.com.samsung.tv.keyvalue"], "KEY_MUTE")
        taps.observe(up, 2)
        taps.observe(up, 2.15)
        taps.observe(dict(up, event="keyDown"), 3)
        taps.observe(up, 3.1)
        self.assertFalse(list(taps.due(3.7)))
        taps.observe(up, 4)
        taps.observe(dict(up, event="willDisappear"), 4.1)
        self.assertFalse(list(taps.due(4.6)))

    def test_cloud_dial_estimates_then_confirms_without_seeding_writes(self):
        self.tv.authorization_required.return_value = False
        self.tv.send_volume_steps.return_value = True
        for platform in ("macOS","Windows"):
            reader = SimpleNamespace(last_cloud_sample=(10, time.time()-600))
            with mock.patch.object(threading.Thread, "start"):
                v = load_worker(platform)({"tv_volume_refresh_seconds":30,"tv_volume_floor":10},
                                          self.tv, menu_dir=self.root, reader=reader)
            self.ctrl.volume = v
            for step, expected in ((2,12),(-1,11)):
                result = self.adapter.execute(tick("rocker","volume",step))
                v._buffer_deadline = time.monotonic() - 1
                v._flush_volume_buffer(0)
                status = protocol.read(self.root / "volume-status.json")
                self.assertIsNone(status["value"])
                self.assertEqual(plugin.dial_feedback(status,result)["caption"], f"TV volume ≈{expected}")
                self.assertIsNone(plugin.dial_feedback(dict(status, session="different"), result))
                self.assertIsNone(plugin.dial_feedback(dict(status, dial_estimate=[17,time.time()-3600]),result))
                confirmed = dict(status, value=13, source="SmartThings")
                self.assertEqual(plugin.dial_feedback(confirmed,result)["value"], .13)
            v._inflight = "relative"
            following = self.adapter.execute(tick("rocker","volume",1))
            self.assertEqual(following["generation"], result["generation"] + 2)
            self.assertIsNone(plugin.dial_feedback(confirmed, following))
            v._stop.set()
        self.tv.set_volume.assert_not_called()

    def test_menu_reconciles_a_report_from_inside_a_completed_burst(self):
        self.tv.authorization_required.return_value = False
        for platform in ("macOS", "Windows"):
            reader = SimpleNamespace(last_cloud_sample=None)
            with mock.patch.object(threading.Thread, "start"):
                v = load_worker(platform)({"tv_volume_refresh_seconds":30,"tv_volume_floor":10},
                                          self.tv, menu_dir=self.root, reader=reader)
            with mock.patch.object(time, "time", return_value=time.time() - 20):
                v._update_dial_estimate(True, -2, None, None)
            stamp = v._dial_steps[-1][0]
            v._update_dial_estimate(True, 1, None, None)
            v._update_dial_estimate(True, -3, None, None)
            reader.last_cloud_sample = (10, stamp)
            for _ in range(2):
                v._publish_menu_status()
                status = protocol.read(self.root / "volume-status.json")
                self.assertEqual(status["display_estimate"], 8)
                self.assertIsNone(status["value"])
                self.assertFalse(v._has_key_baseline())
            v._update_dial_estimate(False, 1, None, None)
            v._publish_menu_status()
            self.assertIsNone(protocol.read(self.root / "volume-status.json")["display_estimate"])
            v._stop.set()

    def test_unchanged_refresh_matches_only_completed_round_trips(self):
        self.tv.authorization_required.return_value = False
        for platform in ("macOS", "Windows"):
            stop = mock.Mock()
            stop.is_set.return_value = stop.wait.return_value = False
            cloud = mock.Mock(return_value=(10, time.time() - 60))
            refresh = mock.Mock(return_value=True)
            reader = vr.VolumeReadback(None, None, cloud, refresh, lambda: True, stop, self.api.logger)
            with mock.patch.object(threading.Thread, "start"):
                v = load_worker(platform)({"tv_volume_refresh_seconds":30,"tv_volume_floor":10},
                                          self.tv, menu_dir=self.root, reader=reader)

            def status():
                v._publish_menu_status()
                return protocol.read(self.root / "volume-status.json")

            def sync():
                self.assertIsNone(reader.read(time.time(), sync_remote=True))
                return status()

            sync()
            for delta in (3, -3, 1, -1):
                v._update_dial_estimate(True, delta, None, None)
            self.assertIsNone(status()["value"])  # A pre-write refresh does not count.
            refresh.return_value = False
            self.assertIsNone(sync()["value"])
            refresh.return_value = True
            matched = sync()
            self.assertEqual((matched["source"], matched["value"]), ("matched", 10))
            self.assertEqual(plugin.dial_feedback(matched, dict(volume_session=matched["session"],
                                                                generation=0))["value"], .1)
            self.assertFalse(v._has_key_baseline())
            v._update_dial_estimate(True, -1, None, None)
            self.assertIsNone(sync()["value"])
            self.assertEqual(status()["display_estimate"], 9)
            v._update_dial_estimate(False, 1, None, None)
            self.assertIsNone(sync()["value"])
            v._stop.set()

    def test_volume_feedback_never_replays_a_turn_without_readback(self):
        volume = self.ctrl.volume
        volume.plugin_steps.return_value = (1, 2)
        volume.plugin_level_after.return_value = None
        self.assertEqual(self.adapter.execute(tick("rocker", "volume", 3))["caption"],
                         "TV volume +3 • level unavailable")
        volume.plugin_steps.assert_called_once_with(3)
        volume.plugin_level_after.assert_called_once_with((1, 2))

    def test_lan_uses_the_live_websocket_without_creating_a_cloud_client(self):
        self.adapter.cloud = False
        self.adapter.execute(tick("button","home",0))
        self.tv.send.assert_called_once_with("KEY_HOME",plugin_guard=mock.ANY)
        self.tv._run.assert_not_called()

    def test_named_plugin_does_not_block_original_volume_dial_or_allow_unrelated_clients(self):
        data = (b"p15\nchubdeck\nf1\nn127.0.0.1:7000\nTST=LISTEN\n"
                b"f2\nn127.0.0.1:7000->127.0.0.1:7001\nTST=ESTABLISHED\n"
                b"p36\ncpython\nf3\nn127.0.0.1:7001->127.0.0.1:7000\nTST=ESTABLISHED\n")
        with mock.patch.object(native_turns.sys,"platform","darwin"), \
             mock.patch.object(native_turns.subprocess,"run",return_value=SimpleNamespace(returncode=0,stderr=b"",stdout=data)), \
             mock.patch.object(native_turns,"plugin_peer",side_effect=[(7001,36),(7001,37)]):
            self.assertTrue(native_turns.available_listener(7000))
            self.assertFalse(native_turns.available_listener(7000))


class PictureTests(unittest.TestCase):
    def test_read_only_press_and_saturated_turns_never_write(self):
        setter, getter = mock.Mock(), mock.Mock()
        picture.adjust("Brightness",12,0,50,1,0,setter,getter,lambda: True)
        picture.adjust("Brightness",50,0,50,1,4,setter,getter,lambda: True)
        setter.assert_not_called()
        getter.assert_not_called()
        with self.assertRaises(RuntimeError):
            picture.adjust("Contrast",12,0,50,1,1,setter,getter,lambda: False)
        setter.assert_not_called()

    def test_mismatched_ddc_readback_never_falls_through_after_a_write(self):
        error = picture.UnknownWrite("no reply")
        with mock.patch.object(picture.sys,"platform","darwin"), \
             mock.patch.object(picture,"mac_ddc",side_effect=error), mock.patch.object(picture,"upnp") as fallback:
            with self.assertRaises(picture.UnknownWrite):
                picture.hardware({},None,None,"brightness",1,lambda: True)
            fallback.assert_not_called()

    def test_bound_upnp_device_advertises_supported_range_and_confirms_new_value(self):
        root = ET.fromstring("""<root><device><deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>
          <manufacturer>Samsung</manufacturer><UDN>uuid:tv</UDN><serviceList><service>
          <serviceType>urn:schemas-upnp-org:service:RenderingControl:1</serviceType>
          <controlURL>/control</controlURL><SCPDURL>/supported</SCPDURL></service></serviceList></device></root>""")
        schema = ET.fromstring("""<scpd><actionList><action><name>GetContrast</name></action>
          <action><name>SetContrast</name></action></actionList><serviceStateTable><stateVariable>
          <name>Contrast</name><allowedValueRange><minimum>0</minimum><maximum>50</maximum>
          <step>2</step></allowedValueRange></stateVariable></serviceStateTable></scpd>""")
        writes, current = [], [48]
        def exchange(url,host,body=None,action=None):
            if url.endswith("/desc"):return root
            if url.endswith("/supported"):return schema
            method = action.split("#")[-1]
            if method=="SetContrast":
                current[0]=int(ET.fromstring(body).findtext(".//DesiredContrast"))
                writes.append(current[0])
            return ET.fromstring(f'<s:Envelope xmlns:s="{vr.SOAP}"><s:Body><u:{method}Response xmlns:u="{vr.RC}1">'
                                 f'<CurrentContrast>{current[0]}</CurrentContrast></u:{method}Response></s:Body></s:Envelope>')
        cfg=dict(volume_upnp_ip="192.168.1.25", volume_upnp_description="http://192.168.1.25/desc",volume_upnp_udn="uuid:tv")
        with mock.patch.object(vr,"xml_request",side_effect=exchange):
            result=picture.upnp(cfg,"contrast",7,lambda:True)
            self.assertEqual((result["value"],writes),(1,[50]))
            cfg["volume_upnp_udn"]="uuid:other"
            with self.assertRaises(picture.Unsupported):
                picture.upnp(cfg,"contrast",-2,lambda:True)
            self.assertEqual(writes,[50])

    def test_software_picture_composes_then_restores_and_respects_external_changes(self):
        ramp = SimpleNamespace(id=3)
        base = [[0.,.32,.75,1.] for _ in range(3)]
        current=[base]
        ramp.read=lambda:current[0]
        ramp.write=lambda value:current.__setitem__(0,value)
        desk=desktop.Desktop({},None)
        desk.open=lambda:ramp
        desk.apply("brightness",-3,lambda: True)
        desk.apply("contrast",4,lambda: True)
        self.assertEqual(current[0],desktop.curve(base,dict(brightness=-3,contrast=4)))
        desk.apply("reset",0,lambda: True)
        self.assertEqual(current[0],base)
        desk.apply("brightness",-3,lambda: True)
        external = [[0.,.2,.4,.8] for _ in range(3)]
        current[0]=external
        with self.assertRaises(picture.Unsupported):
            desk.apply("red",-1,lambda: True)
        self.assertEqual(current[0],external)
