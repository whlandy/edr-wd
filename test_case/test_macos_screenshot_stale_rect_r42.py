"""Guard for round-42 geometry-drift defects (offline, repo code).

Live reproduction this pins, on the workspace :8767 server against the
test-only probe `explore_probe_r42` (accessory-style window, explicit AX ids):

D81 — after the locked window was moved and resized by its own process
(Cocoa `setFrame`, no MCP pointer involved), `screenshot` kept returning the
origin/size from the lock snapshot:

  lock snapshot rect   = (300, 418, 520x332)
  native CG rect after = (200, 290, 800x560)   (CGWindowBounds + AX agree)
  screenshot           = ok:true, origin [300, 418], 1040x664, scope "window"

The captured pixels were the composited desktop at those stale coordinates
(byte-identical to `CGWindowListCreateImage(stale rect, kCGNullWindowID)`),
so the image contained none of the probe's content. `verify_window_lock` and
`get_window_lock` still said `ok:true / locked:true` with the old snapshot.

Root cause is the same short-circuit as D73: `_refresh_connected_window_rectangle`
returns True the moment `rectangle_verified is True`.

Positive control: a fresh `connect` + `lock_window` re-read the live rect and
the next screenshot returned 1600x1120 @ [200, 290] — matching the window.

Evidence: recordings/exploration/evidence/round42/ (X3_shot_before.json,
X5_shot_after_move.json, X7_shot_after_reconnect.json, X9_repeat1/2,
X10_composite_compare.json, X11_shot_fullscreen_probe.png).
"""
from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "recordings" / "exploration" / "evidence" / "round42"


def _ev(name: str) -> dict:
    return json.loads((EVIDENCE / name).read_text())


def test_screenshot_after_resize_does_not_reuse_stale_rectangle():
    """D81: window moved+resized; screenshot made no move and still reported
    the pre-resize rect with capture_scope='window' — a false window capture."""
    before = _ev("X3_shot_before.json")
    after = _ev("X5_shot_after_move.json")

    # Baseline really was the window at the lock rect.
    assert before["ok"] is True
    assert before["origin"] == [300, 418]
    assert (before["width"], before["height"]) == (1040, 664)

    # After the window became (200,290) 800x560 @2x (1600x1120), the capture
    # must not still claim the old rectangle as a window capture.
    live_rect = (200, 290, 1600, 1120)
    got = (after["origin"][0], after["origin"][1], after["width"], after["height"])
    honest = after["ok"] is False or after["capture_scope"] != "window"
    assert honest or got == live_rect, (
        "screenshot after a move+resize still returned the stale lock rect "
        f"{got} (native was {live_rect}) with capture_scope="
        f"{after.get('capture_scope')!r}")


def test_verify_window_lock_flags_rectangle_drift():
    """D81 companion: identity stayed the same (pid/handle/title) but the
    geometry drifted. A 'locked' verify that cannot see that is a false green."""
    verify = _ev("X2d_verify.json")
    snapshot_rect = verify["lock"]["snapshot"]["rectangle"]

    # Live facts: verify was ok:true while the window was 800x560 at (200,290).
    assert verify["ok"] is True and verify["locked"] is True
    assert (snapshot_rect["w"], snapshot_rect["h"]) == (520, 332)

    live_rect = {"x": 200, "y": 290, "w": 800, "h": 560}
    drifted = snapshot_rect != live_rect
    assert not drifted, (
        "verify_window_lock reported ok:true/locked:true while holding a "
        f"stale rectangle {snapshot_rect}; live geometry was {live_rect}")


def test_refresh_rect_short_circuit_ignores_live_move():
    """Root cause: the verified-rect short-circuit never re-reads geometry."""
    pytest = __import__("pytest")
    from target.automation.macos_accessibility import MacOSAccessibilityBackend

    backend = MacOSAccessibilityBackend()

    class _MovedWindows:
        def __init__(self):
            self.calls = 0

        def __call__(self):
            self.calls += 1
            return [{
                "handle": 4168,
                "pid": 5516,
                "app_name": "explore_probe_r42",
                "window_title": "EDR-GA-PROBE-R42",
                "rectangle": {"x": 200, "y": 290, "w": 800, "h": 560},
            }]

    moved = _MovedWindows()
    backend._list_windows_cg = moved  # type: ignore[attr-defined]
    backend._connected_window_snapshot = {
        "pid": 5516,
        "handle": 4168,
        "owner": "explore_probe_r42",
        "title": "EDR-GA-PROBE-R42",
        "rectangle": {"x": 300, "y": 418, "w": 520, "h": 332},
        "rectangle_verified": True,  # set at lock time, before the move
    }

    refreshed = backend._refresh_connected_window_rectangle()
    snapshot = backend._connected_window_snapshot["rectangle"]

    assert refreshed is False or snapshot == {"x": 200, "y": 290, "w": 800, "h": 560}, (
        "refresh trusted the old 'verified' rectangle and never consulted the "
        f"live window list (liveness probe calls={moved.calls}); "
        f"snapshot stayed {snapshot}")


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
