"""Guard for round-67 minimized-window lock defect (offline, repo code).

Live sequence (workspace server :8767, probe `EDR-GA-PROBE-R67`, pid 37188):

  M0 connect{handle:4570,pid,process_name}   => ok / window_identity
  M0 lock_window{strict:false,activate:false} => ok, handle 4570, rect (200,458,520x392)
  M1 native AX set kAXMinimized=true          => AXMinimized=1,
                                                 window 4570 absent from
                                                 CGWindowList optionOnScreenOnly
  M2 verify_window_lock{activate:false}       => ok:false "Window lock mismatch"
  M3 unlock_window; connect{pid}; lock_window => ok:true / verify.ok:true
                                                 handle:null, rectangle:null
  M4 dump_tree                                => window_control_scope_unavailable
                                                 "connected window has no verified CG rectangle"

The lock on an *already-minimized* window is admitted even though the snapshot
carries no native handle and no geometry.  `_state_matches_lock` skips both
identity checks when their lock-side values are None, so a lock with
handle=None degrades to pid+title matching and passes verification.
references/recording.md requires minimized lock windows to refuse capture at
the source, and `dump_tree` does refuse — the admission is the defect.  The
same family as D16 (round-19 observation) and it is the actual root cause of
#533: Wireshark's Qt window was minimized, not un-enumerable by CG.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from target.automation.macos_accessibility import MacOSAccessibilityBackend

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "recordings" / "exploration" / "evidence" / "round67"


def _ev(name: str) -> dict:
    return json.loads((EVIDENCE / name).read_text())


def _minimized_lock() -> dict:
    """The lock the live backend stored for an already-minimized window."""
    lock = _ev("M1_lock_minimized_held.json")["lock"]
    assert lock["handle"] is None
    assert lock["snapshot"]["rectangle"] is None
    return lock


@pytest.mark.parametrize("spec", ["minimized-window-lock"])
def test_minimized_lock_has_no_native_identity(spec: str):
    """Documented live shape: admitted, but with no handle and no rectangle."""
    lock = _minimized_lock()
    assert lock["pid"] == 37188
    assert lock["title_re"] == "EDR\\-GA\\-PROBE\\-R67"
    assert lock["handle"] is None


def test_verify_refuses_a_lock_without_native_identity():
    """A lock with handle=None cannot prove it owns any window."""
    backend = MacOSAccessibilityBackend.__new__(MacOSAccessibilityBackend)
    backend._window_lock = _minimized_lock()
    state = {
        "ok": True,
        "process_name": "explore_probe_r41",
        "pid": 37188,
        "title": "EDR-GA-PROBE-R67",
        "rectangle": None,
        "handle": None,
    }
    assert backend._state_matches_lock(state, backend._window_lock) is False, (
        "pid+title alone must not verify a lock that carries no window handle"
    )


def test_lock_criteria_mismatch_ignores_absent_handle():
    """The same omission must not turn a null-handle lock into a wildcard."""
    backend = MacOSAccessibilityBackend.__new__(MacOSAccessibilityBackend)
    lock = _minimized_lock()
    other = {
        "ok": True,
        "process_name": "explore_probe_r41",
        "pid": 37188,
        "title": "EDR-GA-PROBE-R67",
        "rectangle": {"x": 200, "y": 458, "w": 520, "h": 392},
        "handle": 4570,
    }
    assert backend._state_matches_lock(other, lock) is False
