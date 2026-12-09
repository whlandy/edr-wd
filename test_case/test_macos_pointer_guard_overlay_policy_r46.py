"""D79/D75 guard: the pointer guard and the visibility check must share one
overlay-exemption policy.

Live evidence (round 46): a locked, plainly visible probe window's own button
was rejected with `pointer_target_occluded`. The frontmost CG owner at the
click point was the Dock's desktop-spanning layer (pid 581, layer 20), not any
real content. `_locked_window_visible_state` already exempts Dock/loginwindow;
`_guarded_pointer` did not, so every semantic click read as occluded.
"""

import unittest
from unittest import mock

from target.automation.macos_accessibility import MacOSAccessibilityBackend


def _win(pid, handle, rect):
    return {
        "pid": pid,
        "handle": handle,
        "process_name": None,
        "rectangle": {"x": rect[0], "y": rect[1], "w": rect[2], "h": rect[3]},
    }


class GuardedPointerOverlayPolicyTest(unittest.TestCase):
    def setUp(self):
        self.backend = MacOSAccessibilityBackend()

    def _run_guard(self, windows, chrome_pids, handle=4200, pid=10175):
        rect = {"x": 300, "y": 478, "w": 440, "h": 272}
        verified = {"ok": True, "locked": True}
        lock = {
            "lock": {
                "handle": handle,
                "pid": pid,
                "snapshot": {"rectangle": rect},
            }
        }
        with mock.patch.object(self.backend, "verify_window_lock", return_value=verified), \
             mock.patch.object(self.backend, "get_window_lock", return_value=lock), \
             mock.patch.object(self.backend, "_list_windows_cg", return_value=windows), \
             mock.patch.object(self.backend, "_desktop_chrome_pids", return_value=chrome_pids):
            return self.backend._guarded_pointer("click", ((396, 718),))

    def test_dock_layer_does_not_occlude_visible_target(self):
        dock = _win(581, 22, (0, 0, 1680, 1050))
        target = _win(10175, 4200, (300, 478, 440, 272))
        result = self._run_guard([dock, target], chrome_pids={170, 581})
        self.assertIsNone(result, "Dock chrome must not count as an occluder")

    def test_real_third_party_window_still_occludes(self):
        target = _win(10175, 4200, (300, 478, 440, 272))
        other = _win(28342, 267, (0, 30, 1680, 961))
        result = self._run_guard([other, target], chrome_pids={170, 581})
        self.assertIsNotNone(result)
        self.assertEqual(result["code"], "pointer_target_occluded")

    def test_target_not_frontmost_among_content_occludes(self):
        target = _win(10175, 4200, (300, 478, 440, 272))
        other = _win(28342, 267, (0, 30, 1680, 961))
        dock = _win(581, 22, (0, 0, 1680, 1050))
        result = self._run_guard([dock, other, target], chrome_pids={170, 581})
        self.assertEqual(result["code"], "pointer_target_occluded")


if __name__ == "__main__":
    unittest.main()
