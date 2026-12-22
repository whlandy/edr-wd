"""Guard for round-44 stale-handle read defect (offline, repo code).

D83 — a lock bound to a window handle that no longer exists keeps serving
reads from whatever *current* window happens to sit on the locked rectangle.
The scope binder (`_scope_ax_controls_to_connected_window`) matches AX roots
to the live window by rectangle IoU only; it never compares the locked handle
against a live window handle, so a closed-then-reopened same-titled window at
the same geometry is silently accepted.

Live reproduction on `local-mac-macos` (:8766) with probe `EDR-GA-PROBE-R44`:
  connect/lock dialog h=4190 -> close via AX -> reopen (same title) h=4191
  -> get_window_lock  => locked:true, handle:4190 (dead)
  -> dump_tree        => ok:true, root "EDR-GA-PROBE-R44-DLG" @ (360,30,360x232)
  -> find_control     => ok:true, "details body" @ (377,221,298x26)
Moving the reopened window breaks the IoU match and only then fails closed
(`window_control_scope_unavailable`) — proving the read followed geometry,
not the lock's handle identity.

Evidence: recordings/exploration/evidence/round44/
  L2_lock_dlg.json, L3_after_close.txt, L6_reopened.txt, L7_dump_stale.json,
  L8_find_stale.json, L9_moved.txt, L10_dump_after_move_full.json
"""
from __future__ import annotations

import json
from pathlib import Path

from target.automation.macos_accessibility import MacOSAccessibilityBackend

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "test_case/fixtures/observations" / "round44"


def _ev(name: str) -> dict:
    return json.loads((EVIDENCE / name).read_text())


def _backend(lock: dict, live_rect: dict, live_title: str) -> MacOSAccessibilityBackend:
    backend = MacOSAccessibilityBackend.__new__(MacOSAccessibilityBackend)
    backend._window_lock = lock
    backend._connected_window_snapshot = {
        "ok": True,
        "process_name": "probe",
        "pid": 7283,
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


def test_scope_binder_rejects_live_window_with_a_different_handle():
    """D83: same title + same rectangle must not launder a dead locked handle."""
    lock = _ev("L2_lock_dlg.json")["lock"]
    assert lock["handle"] == 4190

    # The reopened window (handle 4191) sits exactly where the dead one was.
    live_rect = {"x": 360, "y": 30, "w": 360, "h": 232}
    backend = _backend(lock, live_rect, "EDR-GA-PROBE-R44-DLG")

    controls = [_root("w1", "EDR-GA-PROBE-R44-DLG", live_rect)]
    error, scoped = backend._scope_ax_controls_to_connected_window(controls)

    assert error is not None, "a dead locked handle must not bind to a live window"
    assert scoped == []


def test_recorded_stale_dump_shows_read_followed_geometry_not_handle():
    """Documents the live defect: the stale lock returned the reopened tree."""
    stale_dump = _ev("L7_dump_stale.json")
    controls = stale_dump.get("controls") or []
    assert stale_dump["ok"] is True
    assert controls, "live run returned a non-empty tree from a dead handle"
    assert controls[0]["title"] == "EDR-GA-PROBE-R44-DLG"

    after_move = _ev("L10_dump_after_move_full.json")
    assert after_move["ok"] is False
    assert after_move["code"] == "window_control_scope_unavailable"
