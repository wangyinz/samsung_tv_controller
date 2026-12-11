import json
import time
import unittest
from unittest import mock

from test_controller import FakeBackend, RecordingTV, controller, controller_config
from teams_audio import LOOPBACK_UID, SliderGesture


class Meeting(FakeBackend):
    def __init__(self):
        super().__init__()
        self.default = 53
        self.sinks = [53, 117]
        self.bundle = "com.microsoft.teams2.modulehost"
        self.running = True

    def default_output_id(self):
        return self.default

    def audio_device_info(self, device):
        uid, transport = {53: (LOOPBACK_UID, "virt"), 117: ("bound-TV_00000030", "hdmi"),
                          102: ("built-in", "bltn")}[device]
        return dict(uid=uid, transport=transport, name=uid)

    def volume_scalars(self, device):
        return [] if device == 117 else [.37]

    def audio_ids(self, obj, selector, scope):
        if (obj, selector, scope) == (1, "prs#", "glob"):
            return [555]
        assert (obj, selector, scope) == (555, "pdv#", "outp")
        return self.sinks

    def audio_string(self, obj, selector):
        assert (obj, selector) == (555, "pbid")
        return self.bundle

    def audio_uint(self, obj, selector):
        assert (obj, selector) == (555, "piro")
        return self.running


class RouteTests(unittest.TestCase):
    def test_loopback_at_37_percent_can_route_keys_to_the_bound_fixed_tv(self):
        backend = Meeting()
        adjustable, at_max, matches, sink = backend.output_route("bound-TV")
        self.assertEqual((adjustable, at_max, matches), (False, True, True))
        self.assertEqual(sink["teams_route"], (53, 117))

    def test_never_infer_playback_from_attachment_or_another_apps_audio(self):
        for changes in [dict(sinks=[53]), dict(sinks=[102, 53]), dict(sinks=[102, 117, 53]),
                        dict(running=False), dict(bundle="com.microsoft.teams2lookalike"),
                        dict(default=102), dict(audio_ids=mock.Mock(side_effect=RuntimeError))]:
            with self.subTest(changes=changes):
                backend = Meeting()
                vars(backend).update(changes)
                self.assertFalse(backend.output_route("bound-TV")[2])
        self.assertFalse(Meeting().output_route("another-TV")[2])


class GestureTests(unittest.TestCase):
    route = (53, 117)

    def setUp(self):
        self.g = SliderGesture()
        self.g.arm(self.route)
        self.assertIsNone(self.sample(100, 5))

    def sample(self, level, now):
        return self.g.sample(self.route, level, now)

    def test_drag_only_sends_final_absolute_level_once_after_release(self):
        self.g.click(True, True, 5.01)
        for i, value in enumerate([65, 28, 12]):
            self.assertIsNone(self.sample(value, 5.1 + i * .1))
        self.g.click(False, True, 5.4)
        self.assertIsNone(self.sample(12, 5.45))
        self.assertEqual(self.sample(12, 5.6), 12)
        self.assertIsNone(self.sample(12, 6))

    def test_no_copy_on_join_background_change_or_unrelated_click(self):
        self.assertIsNone(self.sample(70, 5.1))
        self.g.click(True, False, 5.2)
        self.g.click(False, False, 5.22)
        self.assertIsNone(self.sample(12, 5.4))
        self.g.click(True, True, 5.45)
        self.g.click(False, True, 5.5)
        self.assertIsNone(self.sample(12, 5.7))

    def test_key_echo_changed_route_and_sleep_cancel_drag(self):
        for cancel in ("key", "disconnect", "sleep"):
            with self.subTest(cancel=cancel):
                self.setUp()
                self.g.click(True, True, 5.1)
                self.g.click(False, True, 5.2)
                if cancel == "key":
                    self.g.cancel_key()
                elif cancel == "disconnect":
                    self.g.arm(None)
                    self.g.arm(self.route)
                self.assertIsNone(self.sample(20, 8 if cancel == "sleep" else 5.4))


class BufferedVolumeTests(unittest.TestCase):
    def test_start_reconnect_and_driver_reset_during_click_never_write_full_volume(self):
        with mock.patch.object(controller, "hdmi_tv_connected", return_value=True):
            tv = RecordingTV()
            tv.get_volume = lambda: (10, time.time())
            volume = controller.VolumeCoordinator(controller_config("smartthings"), tv)
            self.addCleanup(volume.stop)
            volume._refresh_volume()
            ctrl = controller.Controller.__new__(controller.Controller)
            ctrl.volume = volume
            ctrl.backend = Meeting()
            ctrl.cfg = {"tv_audio_output_uid": "bound-TV"}
            slider = ctrl.backend.teams_slider = SliderGesture()
            ctrl.backend.teams_slider_level = mock.Mock(return_value=100)
            route = ctrl._volume_output_state()[3]["teams_route"]
            slider.listening = True
            slider.arm(route)
            ctrl._poll_teams_slider(1)
            slider.arm(None)
            volume.on_hdmi_disconnected()
            volume.on_hdmi_connected()
            slider.arm(route)
            ctrl._poll_teams_slider(2)
            volume._refresh_volume()
            # Opening Control Center as the driver resets from 10 to 100 is
            # indistinguishable from a real slider click to full scale.
            ctrl.backend.teams_slider_level.return_value = 10
            ctrl._poll_teams_slider(3)
            slider.click(True, True, 3.01)
            slider.click(False, True, 3.10)
            ctrl.backend.teams_slider_level.return_value = 100
            ctrl._poll_teams_slider(3.3)
            self.assertEqual(tv.set_volumes, [])
            self.assertEqual(volume._buffer_deadline, 0)
            self.assertEqual(volume._tv_volume, 10)
            # A subsequent hardware key must use the TV's 10, not a cached 100.
            self.assertTrue(volume.handle_key("down", True, False))
            self.assertTrue(tv.volume_set.wait(2))
            self.assertEqual(tv.set_volumes, [9])

    def test_full_scale_reading_preserves_pending_slider_and_explicit_key_to_max(self):
        with mock.patch.object(controller, "hdmi_tv_connected", return_value=True):
            tv = RecordingTV()
            volume = controller.VolumeCoordinator(controller_config("smartthings"), tv)
            self.addCleanup(volume.stop)
            volume.control_center_target(99, lambda: True)
            volume.control_center_target(100, lambda: True)
            self.assertTrue(tv.volume_set.wait(2))
            self.assertEqual(tv.set_volumes, [99])
            tv.volume_set.clear()
            self.assertTrue(volume.handle_key("up", True, False))
            self.assertTrue(tv.volume_set.wait(2))
            self.assertEqual(tv.set_volumes, [99, 100])

    def test_route_switch_during_cloud_authorization_blocks_actual_post(self):
        client = controller.SmartThingsTVClient(controller_config("smartthings"))
        backend = Meeting()
        def resume_after_authorization(*, api_request):
            backend.sinks = [53, 102]
            return client._api_request(*api_request, timeout=1)
        credentials = mock.Mock()
        credentials.read_text.return_value = json.dumps({client._credential_key(): {"accessToken": "test"}})
        with mock.patch.object(controller, "hdmi_tv_connected", return_value=True), \
             mock.patch.object(controller, "SMARTTHINGS_CREDENTIALS_FILE", credentials), \
             mock.patch.object(controller.urllib_request, "urlopen") as send, \
             mock.patch.object(client, "_run", side_effect=resume_after_authorization):
            self.assertFalse(client.set_routed_volume(12, lambda: backend.output_route("bound-TV")[2]))
            send.assert_not_called()
            # An explicit TV menu change remains independent of the Teams route.
            send.return_value.__enter__.return_value.read.return_value = b'{"results":[{"status":"COMPLETED","id":"1"}]}'
            self.assertTrue(client.set_volume(12))
            send.assert_called_once()

    def test_switching_to_headphones_cancels_slider_or_key_before_send(self):
        for source in ("slider", "key"):
            with self.subTest(source=source), mock.patch.object(controller, "hdmi_tv_connected", return_value=True):
                tv, backend = RecordingTV(), Meeting()
                volume = controller.VolumeCoordinator(controller_config("smartthings"), tv)
                try:
                    def guard():
                        return backend.output_route("bound-TV")[2]
                    if source == "slider":
                        volume.control_center_target(12, guard)
                    else:
                        self.assertTrue(volume.handle_key("up", True, False, route_guard=guard))
                    backend.sinks = [53, 102]
                    limit = time.monotonic() + 2
                    while time.monotonic() < limit and volume._volume_write_generation == 0:
                        time.sleep(.02)
                    self.assertGreater(volume._volume_write_generation, 0)
                    self.assertEqual((tv.sent, tv.set_volumes), ([], []))
                finally:
                    volume.stop()

    def test_slider_at_zero_applies_once_to_verified_tv(self):
        with mock.patch.object(controller, "hdmi_tv_connected", return_value=True):
            tv = RecordingTV()
            volume = controller.VolumeCoordinator(controller_config("smartthings"), tv)
            try:
                volume.control_center_target(0, lambda: True)
                self.assertTrue(tv.volume_set.wait(2))
                self.assertEqual(tv.set_volumes, [0])
            finally:
                volume.stop()
