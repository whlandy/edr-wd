"""Guard for round-38 stale-lock lifecycle defects (offline, repo code).

Two findings this pins, both reproduced live on `local-mac-macos` against a
self-closing probe window (`tools/explore_probe_lifecycle`, round 38):

1. D73 — after the locked window's owning process exited, `screenshot`
   returned `ok:true / capture_scope:"window"` while the *only* window it
   named is gone. `_refresh_connected_window_rectangle` short-circuits on
   `rectangle_verified is True`, so the stale locked rectangle is reused and
   `CGWindowListCreateImage(kCGNullWindowID)` grabs whatever is at those
   coordinates now — and still labels it a window capture.

2. D74 — `connect(process_name=...)` with no visible window falls back to the
   stale in-memory session instead of failing. Live: `is_window_open` said
   `found:false/count:0` (pid 343 confirmed dead by `ps`) yet
   `connect{process_name:"explore_probe_lifecycle"}` returned
   `ok:true / matched:"process_name" / pid:343`.

Evidence: recordings/exploration/evidence/round38/
  E3_verify_after_close.json, E4_screenshot_after_close.json,
  E4b_connect_dead.json, E4b_is_window_open.json, E4c_connect_dead_again.json
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "recordings" / "exploration" / "evidence" / "round38"


def _ev(name: str) -> dict:
    return json.loads((EVIDENCE / name).read_text())


def test_screenshot_after_owning_process_exit_is_not_a_window_capture():
    """D73: a destroyed window must not yield ok:true window-scoped evidence."""
    live = _ev("E4_screenshot_after_close.json")
    # Pin the exact live shape so a future run keeps proving the point.
    assert live["ok"] is True, "live run no longer shows the defect"
    assert live["capture_scope"] == "window"

    # The requirement: screenshot on a dead/unverified window must fail closed
    # (like dump_tree does) or report capture_scope != "window".
    honest = live["ok"] is False or live["capture_scope"] != "window"
    assert honest, (
        "screenshot returned ok:true with capture_scope='window' for a window "
        "whose owning process has exited; stale rectangle origin="
        f"{live.get('origin')} size={live.get('width')}x{live.get('height')}"
    )


def test_refresh_does_not_trust_a_previously_verified_rectangle():
    """D73 root cause: rectangle_verified short-circuit skips the liveness re-read."""
    from target.automation.macos_accessibility import MacOSAccessibilityBackend

    backend = MacOSAccessibilityBackend()

    class _DeadWindows:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self):
            self.calls += 1
            return []  # the owning process is gone: no live window matches

    dead = _DeadWindows()
    backend._list_windows_cg = dead  # type: ignore[attr-defined]
    backend._connected_window_snapshot = {
        "pid": 343,
        "handle": 4131,
        "title": "EDR-GA-PROBE-R38",
        "rectangle": {"x": 640, "y": 358, "w": 480, "h": 332},
        "rectangle_verified": True,  # set when the window was alive
    }

    refreshed = backend._refresh_connected_window_rectangle()

    # A stale-but-"verified" rectangle must not be treated as still valid.
    assert refreshed is False, (
        "rectangle stayed 'verified' after the window vanished; "
        f"liveness probe was called {dead.calls} times")


def test_connect_by_process_name_after_exit_does_not_return_stale_pid():
    """D74: connect must not answer ok:true from a dead session."""
    die = _ev("E4b_connect_dead.json")
    alive = _ev("E4b_is_window_open.json")

    # Live facts worth pinning: the window enumeration was honest …
    assert alive["found"] is False and alive["count"] == 0
    # … while connect still claimed success against a dead pid.
    assert die["ok"] is True and die.get("pid") == 343

    # Requirement: when no visible window exists and the prior process is not
    # running, connect must fail closed rather than echo the old pid.
    honest = die["ok"] is False
    assert honest, (
        "connect{process_name} returned ok:true/pid=343 although "
        "is_window_open reported count=0 and ps showed the pid gone")


def test_duplicate_connect_keeps_lying_until_a_real_window_exists():
    """D74 stability: the stale fallback is reproducible, not a one-off race."""
    second = _ev("E4c_connect_dead_again.json")
    # Same lie on a second call: still ok:true, still pid 343, no live window.
    assert second["ok"] is True and second.get("pid") == 343
