"""Guard for round-61 cross-process AX scope defect (offline, repo code).

D104 — two live instances of the same application (`.app` launched twice with
different `-AppleLanguages`) share one AX address: the tree enumeration script
targets `tell process "<name>"`, which System Events resolves to the *first*
process with that name — never the connected pid. The scope binder then matches
AX roots to the connected window **by rectangle only**, so a same-named sibling
sitting on the connected window's rectangle is accepted as the connected window.

Live reproduction on `local-mac-macos` (:8766 deployed 7bff499), Calculator:

  zh instance pid 9489  window "计算器"      @ (324,542,230x408)
  en instance pid 29766 window "Calculator"  @ (324,542,230x408)   <- connected

  connect {pid:29766, title_re:"^Calculator$"}  => ok, matched:pid
  dump_tree                                      => ok:true, root "计算器"
  find_control {"text":"calculator.fill"}        => ok:true, control_id 33
  click {"control_id":33}                        => ok, method dry_run, (528,568)

Separating the rectangles (my instance moved to 700,300) turned the same read
into `ok:false / window_control_scope_unavailable` — the read was following
geometry, not the connected pid.

Evidence: recordings/exploration/evidence/round61/
  C5_connect_en_coincident.json, D7_dump_en_coincident_3x.txt,
  D6_dump_connected_en_moved.json, F1_find_under_en_connect.json,
  K1_click_dryrun_under_en.json, N1_native_identities.txt
"""
from __future__ import annotations

from target.automation.macos_accessibility import MacOSAccessibilityBackend


def _root(path: str, title: str, rect: dict) -> dict:
    return {
        "control_id": 1, "depth": 0, "window_title": "", "role": "",
        "class_name": "", "subrole": "", "title": title, "text": title,
        "description": "", "value": "", "automation_id": "", "identifier": "",
        "is_enabled": True, "is_visible": True, "rectangle": rect,
        "focused": False, "selected": False, "checked": None,
        "path": path, "protected": False,
    }


def _backend_locked_to(pid: int, title: str, rect: dict) -> MacOSAccessibilityBackend:
    backend = MacOSAccessibilityBackend.__new__(MacOSAccessibilityBackend)
    backend._window_lock = {"pid": pid, "handle": 4415, "strict": True,
                            "title_re": "^Calculator$"}
    backend._connected_app = "Calculator"
    backend._connected_pid = pid
    backend._connected_window_snapshot = {
        "ok": True, "process_name": "Calculator", "pid": pid, "title": title,
        "rectangle": rect, "handle": 4415, "rectangle_verified": True,
    }
    backend._list_windows_cg = lambda: [
        {"pid": pid, "handle": 4415, "window_title": title, "rectangle": rect}]
    return backend


def test_scope_binder_rejects_a_sibling_instance_with_a_different_title():
    """D104: matching geometry alone must not launder another process's tree.

    The connected instance's root carries "Calculator"; the enumerated tree's
    root carries the sibling's title "计算器". Both sit on the same rectangle,
    so the geometry-only binder accepts the wrong tree today.
    """
    rect = {"x": 324, "y": 542, "w": 230, "h": 408}
    backend = _backend_locked_to(29766, "Calculator", rect)

    sibling_tree = [_root("w1", "计算器", rect)]
    error, scoped = backend._scope_ax_controls_to_connected_window(sibling_tree)

    assert error is not None, (
        "AX tree of a same-named sibling instance must not bind to the "
        "connected window on geometry alone")
    assert scoped == []


def test_connected_pid_is_available_to_the_tree_enumeration():
    """D104: the enumeration must be addressable by the connected pid.

    `_ax_tree_script` only receives a process *name*, which System Events
    resolves to the first process with that name. A pid-scoped enumeration is
    what makes the read follow the connection rather than launch order.
    """
    rect = {"x": 324, "y": 542, "w": 230, "h": 408}
    backend = _backend_locked_to(29766, "Calculator", rect)

    script = backend._ax_tree_script("Calculator", 4)
    assert "first application process whose unix id is 29766" in script
    assert backend._connected_pid == 29766
