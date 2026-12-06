"""Round-74: occlusion must be decided by input hit-test, not window geometry.

Round-74 found the macOS pointer guard refusing a click on a window that was
visibly on top: a full-screen ``UURemoteServer`` CGWindowList entry
(layer 2147483631, `0,0,1680x1050`) was listed front-to-back above the target,
so ``_guarded_pointer`` reported ``pointer_target_occluded``. A controlled live
test (ephemeral probe window, real ``cliclick`` click, AXPress control) showed
the overlay does not intercept input: a real click on the probe changed its
AX-visible label, and ``AXUIElementCopyElementAtPosition`` never attributed a
point to the overlay's pid.

So "CG geometry covers the point" is not the same fact as "input is
intercepted". The fix: when geometry says another window covers a point, ask
Accessibility who owns the point. If the hit test attributes it back to the
locked window, the covering entry is pass-through and the click proceeds; a
different owner, or an unanswerable hit test, keeps the guard closed.

These guards use the real backend with its geometry/hit-test bounds stubbed so
they run fully offline.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from target.automation.macos_accessibility import MacOSAccessibilityBackend  # noqa: E402


LOCK_RECT = {"x": 100, "y": 100, "w": 200, "h": 200}
LOCK_HANDLE = 500
LOCK_PID = 900


class _GuardBackend(MacOSAccessibilityBackend):
    """Real backend; only the four IO boundaries are stubbed."""

    def __init__(self, *, windows, hit_test, verify_ok=True):
        self._window_lock = {
            "pid": LOCK_PID,
            "handle": LOCK_HANDLE,
            "snapshot": {"pid": LOCK_PID, "handle": LOCK_HANDLE,
                         "rectangle": dict(LOCK_RECT)},
        }
        self._windows = windows
        self._hit = hit_test
        self._verify_ok = verify_ok
        self.hit_test_calls = []

    def verify_window_lock(self, activate: bool = True) -> dict:
        return {"ok": True, "locked": True} if self._verify_ok else {"ok": False}

    def _list_windows_cg(self, *, strict: bool = False):
        return self._windows

    def _desktop_chrome_pids(self):
        return set()

    def _run_hit_test(self, x, y):
        self.hit_test_calls.append((x, y))
        return self._hit


def _locked_window():
    return {"app_name": "Target", "pid": LOCK_PID, "handle": LOCK_HANDLE,
            "rectangle": dict(LOCK_RECT)}


def _overlay():
    return {"app_name": "UURemoteServer", "pid": 4242, "handle": 4534,
            "rectangle": {"x": 0, "y": 0, "w": 1680, "h": 1050}}


# ---- the fix ---------------------------------------------------------------

def test_pass_through_overlay_does_not_refuse_the_click():
    """Geometry covers the point, but input lands on the locked window."""
    backend = _GuardBackend(
        windows=[_overlay(), _locked_window()],
        hit_test={"pid": LOCK_PID, "window_number": LOCK_HANDLE, "handle": LOCK_HANDLE},
    )
    assert backend._guarded_pointer("click", ((150, 150),)) is None
    assert backend.hit_test_calls == [(150, 150)]


def test_hit_test_pid_match_without_window_number_also_authorizes():
    """A locked window whose hit element carries no CGWindowID still matches."""
    backend = _GuardBackend(
        windows=[_overlay(), _locked_window()],
        hit_test={"pid": LOCK_PID, "window_number": None, "handle": None},
    )
    assert backend._guarded_pointer("click", ((150, 150),)) is None


# ---- the guard must stay closed --------------------------------------------

def test_a_real_covering_window_still_refuses():
    """Hit test attributes the point to the covering window: refuse."""
    backend = _GuardBackend(
        windows=[_overlay(), _locked_window()],
        hit_test={"pid": 4242, "window_number": 4534, "handle": 4534},
    )
    result = backend._guarded_pointer("click", ((150, 150),))
    assert result is not None
    assert result["code"] == "pointer_target_occluded"
    assert result["hit_test"]["pid"] == 4242
    assert result["cover"]["pid"] == 4242


def test_unavailable_hit_test_is_not_proof_of_occlusion_but_stays_closed():
    """No hit test -> unknown: must not report as occluded-with-evidence, and
    must not open the click either."""
    backend = _GuardBackend(
        windows=[_overlay(), _locked_window()],
        hit_test=None,
    )
    result = backend._guarded_pointer("click", ((150, 150),))
    assert result is not None
    assert result["code"] == "pointer_target_occluded"
    assert result["hit_test"] is None
    assert result["cover"]["pid"] == 4242


def test_point_with_no_geometric_owner_and_no_hit_refuses():
    backend = _GuardBackend(windows=[_locked_window()], hit_test=None)
    result = backend._guarded_pointer("click", ((900, 900),))
    assert result is not None
    assert result["code"] == "pointer_target_occluded"


def test_hit_test_not_consulted_when_geometry_already_matches():
    """Do not pay for a hit test when the locked window is on top."""
    backend = _GuardBackend(windows=[_locked_window()], hit_test=None)
    assert backend._guarded_pointer("click", ((150, 150),)) is None
    assert backend.hit_test_calls == []


def test_drag_checks_every_point():
    backend = _GuardBackend(
        windows=[_overlay(), _locked_window()],
        hit_test={"pid": LOCK_PID, "window_number": LOCK_HANDLE, "handle": LOCK_HANDLE},
    )
    assert backend._guarded_pointer("drag", ((150, 150), (250, 250))) is None
    assert backend.hit_test_calls == [(150, 150), (250, 250)]


def test_foreground_unverifiable_still_short_circuits():
    backend = _GuardBackend(windows=[_locked_window()], hit_test=None,
                            verify_ok=False)
    result = backend._guarded_pointer("click", ((150, 150),))
    assert result["code"] == "input_desktop_unavailable"
    assert backend.hit_test_calls == []
