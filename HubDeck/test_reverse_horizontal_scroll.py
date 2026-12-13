import copy
import unittest
from unittest.mock import Mock

from reverse_horizontal_scroll import reverse


class ReverseScrollTests(unittest.TestCase):
    def setUp(self):
        self.summary = {"active": "active", "profiles": [{"id": "active", "name": "Main"}]}
        self.scroll = {
            "action": "core.scroll",
            "params": {"axis": "horizontal", "amount": 7, "futureOption": "persist"},
            "look": {"label": "Scroll"},
            "accel": True,
        }
        self.controls = {"rollers.0": self.scroll, "rollers.1": {"action": "core.hotkey"}}
        self.api = Mock()
        self.api.request.side_effect = lambda _path: copy.deepcopy(self.summary)
        self.api.profile.side_effect = lambda _pid: {"controls": copy.deepcopy(self.controls)}
        self.api.set.side_effect = lambda _pid, control, binding: self.controls.update({control: binding})

    def test_two_toggles_preserve_binding(self):
        original = copy.deepcopy(self.controls)
        self.assertEqual(reverse(self.api, "Roller 1"), ("Main", -7))
        expected = copy.deepcopy(original["rollers.0"])
        expected["params"]["amount"] = -7
        self.api.set.assert_called_once_with("active", "rollers.0", expected)
        self.assertEqual(reverse(self.api, "Roller 1"), ("Main", 7))
        self.assertEqual(self.controls, original)

    def test_missing_amount_uses_hubdeck_default(self):
        self.scroll["params"].pop("amount")
        self.assertEqual(reverse(self.api, "rollers.0"), ("Main", -3))

    def test_rejects_other_actions_axes_and_invalid_values(self):
        with self.assertRaises(ValueError):
            reverse(self.api, "Roller 2")
        self.scroll["params"]["axis"] = "vertical"
        with self.assertRaises(ValueError):
            reverse(self.api, "Roller 1")
        self.scroll["params"]["axis"] = "horizontal"
        for amount in (None, True, 0, 3.5, "3", 11, float("inf"), float("nan")):
            with self.subTest(amount=amount):
                self.scroll["params"]["amount"] = amount
                with self.assertRaises(ValueError):
                    reverse(self.api, "Roller 1")
        self.api.set.assert_not_called()

    def test_detects_profile_switch_before_write(self):
        self.api.request.side_effect = [self.summary, {"active": "other"}]
        with self.assertRaisesRegex(ValueError, "changed"):
            reverse(self.api, "Roller 1")
        self.api.set.assert_not_called()

    def test_detects_binding_change_before_write(self):
        self.api.profile.side_effect = [
            {"controls": copy.deepcopy(self.controls)},
            {"controls": {"rollers.0": {"action": "core.hotkey"}}},
        ]
        with self.assertRaisesRegex(ValueError, "changed"):
            reverse(self.api, "Roller 1")
        self.api.set.assert_not_called()


if __name__ == "__main__":
    unittest.main()
