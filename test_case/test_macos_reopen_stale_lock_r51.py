"""Guard for round-51 dialog close/reopen defect (offline, repo code).

Round-51 covers category 1 "提示框关闭后重开" on a live probe app
(`EDR-GA-PROBE-R51`, pid 17418, workspace server :8767, real clicks on).

Live sequence (evidence/round51/A*.json):
  A7  lock details dialog               => handle 4301
  A8  click "Close Details"             => ok:true; window 4301 gone (A9)
  A10 get_window_lock                   => locked:true, handle 4301 (dead)
  A11 verify_window_lock                => ok:false, "Window lock mismatch"  (honest)
  A15 reopen dialog out-of-band          => new instance handle 4305
  A21 get_window_lock                   => still locked:true, handle 4303 (dead)
  A22 dump_tree                         => ok:true, 9 controls, root
                                           "Probe Details R51" @ (640,478,380x232)
  A23 find_control identifier=probe-details-body
                                        => ok:true, text "details body #3"
Conclusion: same D83 root cause (scope binder matches on geometry, never on
live handle) reached through *close then reopen*, where the new instance has a
different CG window number but the identical rectangle.  It is the third live
reproduction of D83 (rounds 44, 38/73, 51).

Separately (A31): while a popup menu owned by the same process is open, the
menu's helper window becomes the AX "active" window, so a strict lock on the
main window refuses its own menu item with "Window lock mismatch" —
a transient-menu dispatch gap, not a scope-binder issue.  That is recorded as
an observation (D98) and is not asserted here (needs a product decision).
"""
from __future__ import annotations

import json
from pathlib import Path

from target.automation.macos_accessibility import MacOSAccessibilityBackend

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "test_case/fixtures/observations" / "round51"


def _ev(name: str) -> dict:
    return json.loads((EVIDENCE / name).read_text())


def _backend(lock: dict, live_rect: dict, live_title: str) -> MacOSAccessibilityBackend:
    backend = MacOSAccessibilityBackend.__new__(MacOSAccessibilityBackend)
    backend._window_lock = lock
    backend._connected_window_snapshot = {
        "ok": True,
        "process_name": "probe_r51",
        "pid": lock["pid"],
        "title": live_title,
        "rectangle": live_rect,
        "handle": lock["handle"],
        "rectangle_verified": True,
    }
    backend._list_windows_cg = lambda: [
        {"pid": backend._connected_window_snapshot["pid"], "handle": lock["handle"] + 1,
         "window_title": live_title, "rectangle": live_rect}]
    return backend


def _root(path: str, title: str, rect: dict) -> dict:
    return {
        "control_id": 1, "depth": 0, "window_title": "", "role": "",
        "class_name": "", "subrole": "", "title": title, "text": title,
        "description": "", "value": "", "automation_id": "", "identifier": "",
        "is_enabled": True, "is_visible": True, "rectangle": rect,
        "focused": False, "selected": False, "checked": None,
        "path": path, "protected": False,
    }


def test_lock_retained_after_dialog_closed():
    """A closed dialog's lock must not keep reporting locked:true unchallenged."""
    before = _ev("A10_lock_after_close.json")
    assert before["ok"] is True
    assert before["locked"] is True
    assert before["lock"]["handle"] == 4301
    # verify_window_lock is honest here, but get_window_lock still says locked.
    verify = _ev("A11_verify_after_close.json")
    assert verify["ok"] is False
    assert verify["locked"] is True


def test_reopened_dialog_read_under_dead_handle_lock():
    """D83 via reopen: the read must not follow the new instance's geometry."""
    lock = _ev("A21_lock_dead.json")["lock"]
    assert lock["handle"] == 4303  # second instance, already closed again

    live_rect = {"x": 640, "y": 478, "w": 380, "h": 232}  # identical geometry
    backend = _backend(lock, live_rect, "Probe Details R51")

    controls = [_root("w1", "Probe Details R51", live_rect)]
    error, scoped = backend._scope_ax_controls_to_connected_window(controls)

    assert error is not None, "a dead locked handle must not bind to the reopened dialog"
    assert scoped == []


def test_recorded_reopen_dump_followed_geometry():
    """Documents the live defect: 9 controls came back for a dead handle."""
    dump = _ev("A22_dump_deadlock.json")
    assert dump["ok"] is True
    assert dump["count"] == 9
    body = [c for c in dump["controls"] if c.get("identifier") == "probe-details-body"]
    assert body and body[0]["text"] == "details body #3"

    found = _ev("A23_find_deadlock.json")
    assert found["ok"] is True
    assert found["count"] == 1
    assert found["matches"][0]["text"] == "details body #3"
