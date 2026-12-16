"""Exercise graphical settings validation and rollback without touching LaunchAgents."""

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock


spec = importlib.util.spec_from_file_location(
    "configure_settings", Path(__file__).resolve().parents[1] / "configure_settings.py"
)
settings_ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(settings_ui)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name)
        self.config = self.app / "config.json"
        self.settings = dict(
            tv_ip="192.0.2.3",
            hotkey="Ctrl+Cmd+P",
            tv_hdmi_edid_sha256="a" * 64,
            other_option=[42],
        )
        self.original = json.dumps(self.settings).encode()
        self.config.write_bytes(self.original)
        self.form = dict(
            tv_ip=self.settings["tv_ip"], hotkey="Ctrl+Cmd+P", idle_minutes="0",
            respect_display_required=True, enable_volume_control=False,
            enable_mouse_move_wake=True, hdmi="", snapshot=settings_ui.snapshot(self.original),
        )
        self.helper = dict(
            APP_DIR=self.app, CONFIG=self.config, PYTHON="python", CONTROLLER="controller",
            running_controller_pid=Mock(return_value=None),
            stop_loaded_agent=Mock(),
            run_bounded=Mock(),
            bootstrap_running_agent=Mock(),
            service_loaded=Mock(return_value=False),
            atomic_config=self.config.write_bytes,
            display_candidates=Mock(return_value=[]),
        )

    def test_disconnected_save_preserves_binding_and_unknown_fields(self):
        settings_ui.save(self.helper, self.form)
        saved = json.loads(self.config.read_bytes())
        self.assertEqual(saved["other_option"], [42])
        self.assertEqual(saved["tv_hdmi_edid_sha256"], self.settings["tv_hdmi_edid_sha256"])
        self.assertFalse(saved["enable_idle_off"])
        self.assertFalse(saved["enable_volume_control"])
        self.assertTrue(saved["enable_mouse_move_wake"])
        self.helper["bootstrap_running_agent"].assert_not_called()

    def test_removed_hdmi_display_and_stale_form_reject_changes(self):
        with self.assertRaisesRegex(RuntimeError, "no longer connected"):
            settings_ui.save(self.helper, dict(self.form, hdmi="b" * 64))
        self.config.write_bytes(self.original + b"\n")
        with self.assertRaisesRegex(RuntimeError, "changed while"):
            settings_ui.save(self.helper, self.form)
        self.assertEqual(self.config.read_bytes(), self.original + b"\n")

    def test_validation_rejects_infinite_idle_before_any_mutation(self):
        with self.assertRaisesRegex(ValueError, "finite"):
            settings_ui.save(self.helper, dict(self.form, idle_minutes="inf"))
        self.assertEqual(self.config.read_bytes(), self.original)
        self.helper["stop_loaded_agent"].assert_not_called()

    def test_hotkey_failure_restores_config_and_restarts(self):
        self.helper["running_controller_pid"].return_value = 42
        (self.app / "status.json").write_text(json.dumps(dict(pid=42, running=True, state="awake")))
        self.helper["run_bounded"].side_effect = RuntimeError("Shortcut already in use")
        with self.assertRaisesRegex(RuntimeError, "already in use"):
            settings_ui.save(self.helper, dict(self.form, hotkey="Ctrl+Cmd+Y"))
        self.assertEqual(self.config.read_bytes(), self.original)
        self.helper["stop_loaded_agent"].assert_called_once()
        self.helper["bootstrap_running_agent"].assert_called_once()

    def test_enabling_volume_requires_confirmed_fixed_audio_output(self):
        form = dict(self.form, enable_volume_control=True)
        with self.assertRaisesRegex(ValueError, "Bind the current TV audio output"):
            settings_ui.save(self.helper, form)
        self.helper["run_bounded"].return_value = (
            0, json.dumps(dict(adjustable=False, physical_uid="tv-output",
                               name="Samsung TV", manufacturer="Samsung")), ""
        )
        with self.assertRaisesRegex(RuntimeError, "changed before saving"):
            settings_ui.save(self.helper, dict(form, audio_uid="different-output"))
        settings_ui.save(self.helper, dict(form, audio_uid="tv-output"))
        self.assertEqual(json.loads(self.config.read_bytes())["tv_audio_output_uid"], "tv-output")

    def test_picture_off_save_uses_existing_resume_guard(self):
        self.helper["running_controller_pid"].return_value = 42
        (self.app / "status.json").write_text(json.dumps(dict(pid=42, running=True, state="picture_off")))
        with self.assertRaisesRegex(RuntimeError, "Wake the TV"):
            settings_ui.save(self.helper, dict(self.form, tv_ip="192.0.2.7"))
        settings_ui.save(self.helper, self.form)
        marker = json.loads((self.app / "hubdeck-plugin-reload.json").read_bytes())
        self.assertEqual(marker["pid"], 42)
        self.assertEqual(marker["hdmi"], self.settings["tv_hdmi_edid_sha256"])


if __name__ == "__main__":
    unittest.main()
