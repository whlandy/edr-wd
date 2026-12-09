"""Guard for round-69 lock-kept-on-refusal / false-activation defect (D116).

Live sequence (workspace server :8767, Wireshark pid 51914, Qt, un-minimized):

  M13 connect{pid:51914}                          => ok / matched:"pid"
  M14 lock_window{pid,strict:true,activate:true}  => ok:true, handle 3858,
                                                     verify.ok:true, frontmost Wireshark
  N2 native AX kAXMinimized=true                  => 3858 leaves the on-screen
                                                     CGWindowList
  M15 verify_window_lock{activate:false}          => ok:false "Window lock mismatch",
                                                     locked:true, active has no handle
  M16 get_window_lock                             => locked:true
  M17 verify_window_lock{activate:true}           => activation.ok:true,
                                                     activation.window_found:true,
                                                     window still minimized/off-screen

Two linked honesty gaps:
  1. `verify_window_lock` returns `locked: True` on a refused verification and
     the backend keeps `_window_lock`, so `get_window_lock` says locked:true.
     `lock_window` clears an unverified lock; `verify_window_lock` does not.
  2. `activate_app` reports `window_found: true` from `list_windows`, which
     lists minimized windows as visible (the #205 family: visible:true,
     rectangle:null). The window never came back on-screen.

The strict xfails below encode the intended contract. They flip to failures
("XPASS") the moment the behavior is fixed, which is the counterexample: a fix
that still claims locked/restored cannot pass silently.

SUPERSEDED (round 72): these assertions read frozen evidence JSON, so they can
never observe a fix — an "xfail here = still broken" reading is wrong, and round
71 reported exactly that.  The two contract tests are now historical-shape
assertions documenting the pre-fix live values, and the living contract is
driven against the backend code in
`test_case/test_macos_refused_verify_releases_lock_r72.py` (fix confirmed:
5 passed; reverting the fix turns 3 of them red).

Live evidence: recordings/exploration/evidence/round69/
Windows App (pid 29259) reproduced the same false `window_found` on activation.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from target.automation.macos_accessibility import MacOSAccessibilityBackend

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "recordings" / "exploration" / "evidence" / "round69"


def _ev(name: str) -> dict:
    return json.loads((EVIDENCE / name).read_text())


def _lock_before_minimize() -> dict:
    """The lock the live backend confirmed before the window was minimized."""
    lock = _ev("M14_lock_before_minimize.json")["lock"]
    assert lock["handle"] == 3858
    return lock


def test_refused_verify_reports_the_live_shape():
    """Documented live shape: honest failure message, contradictory flags."""
    v = _ev("M15_verify_minimized_while_locked.json")
    assert v["ok"] is False
    assert v["error"] == "Window lock mismatch"
    assert "code" not in v, "refusal carries no stable code at all"
    assert "handle" not in v["active"], "minimized window has no CG handle"
    assert v["locked"] is True
    g = _ev("M16_getlock_minimized_while_locked.json")
    assert g["locked"] is True, "the refused lock is still held backend-side"


def test_pre_fix_evidence_claimed_locked_on_refusal():
    """Historical shape only. `ok:false` + `locked:true` was the defect."""
    v = _ev("M15_verify_minimized_while_locked.json")
    assert v["ok"] is False
    assert v["locked"] is True, (
        "pre-fix evidence: a refused verify still advertised a held lock"
    )


def test_pre_fix_evidence_claimed_activation_without_restore():
    """Historical shape only. Live contract: r72 `restored` / `activation_no_visible_window`."""
    v = _ev("M17_verify_minimized_activate.json")
    activation = v["activation"]
    assert activation["ok"] is True
    assert activation["window_found"] is True
    assert v["ok"] is False, "verification refused"
    assert "handle" not in v["active"], "window never returned on-screen"


def test_minimized_state_does_not_satisfy_a_live_handle_lock():
    """The recovered active state is what verify saw; it must not match."""
    backend = MacOSAccessibilityBackend.__new__(MacOSAccessibilityBackend)
    lock = _lock_before_minimize()
    state = _ev("M15_verify_minimized_while_locked.json")["active"]
    assert backend._state_matches_lock(state, lock) is False
