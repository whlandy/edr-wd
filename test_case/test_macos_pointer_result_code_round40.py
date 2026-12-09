"""Guard for round-40 pointer receipt corruption and occlusion-guard asymmetry.

Two findings pinned here, both discovered live on macOS while the real-click
guard was ON (workspace server :8767, probe `EDR-GA-PROBE-R40`):

D78 — `target/scroll/pointer_result.py::code_for` rewrites a precise backend
code into a wrong one. The backend returns
`{"code": "pointer_target_occluded", "error": "pointer point is outside or
covered by another CG window"}`. Because `pointer_target_occluded` is not a
member of `STABLE_POINTER_CODES`, the passthrough check rejects it, and the
fallback substring scan then matches `"outside"` before `"occlud"`'s intent
is honored — so `normalize()` reports `point_outside_window` for a point that
is inside the window's rectangle and merely covered. A caller that reads the
code cannot distinguish "you clicked the wrong place" from "something is drawn
over it".

D79 — the two macOS occlusion judgments disagree about which non-interactive
overlays may be ignored. `_locked_window_visible_state` skips Dock/loginwindow
("desktop chrome") windows, but `_guarded_pointer` — the real-click gate —
does not, and neither path ignores a full-screen, mouse-transparent remote
helper window. The result is that a window which verifies as unoccluded can
still never receive a pointer event.

These tests are offline and use the live payload shapes captured in
`recordings/exploration/evidence/round40/`.
"""
from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "recordings" / "exploration" / "evidence" / "round40"


def _stack() -> dict:
    return json.loads((EVIDENCE / "C1_owner_stack.json").read_text())


# The exact payload the macOS backend returned for
# `click{automation_id: "probe-close-details"}` on a locked, foreground window.
BACKEND_OCCLUDED = {
    "ok": False,
    "code": "pointer_target_occluded",
    "error": "pointer point is outside or covered by another CG window",
    "strategy": "ax_center_click",
}


def test_backend_occlusion_code_survives_normalization():
    """D78: normalize() must not relabel occlusion as a wrong-place point."""
    from target.scroll.pointer_result import normalize

    out = normalize(dict(BACKEND_OCCLUDED), tool="scroll")
    assert out["code"] == "pointer_target_occluded", (
        "backend returned pointer_target_occluded (point inside the window, "
        f"covered by another window) but the envelope reported {out['code']!r}"
    )


def test_backend_occlusion_code_is_a_stable_code():
    """D78 root cause: the backend's own code is missing from the stable set."""
    from target.scroll.pointer_result import STABLE_POINTER_CODES

    assert "pointer_target_occluded" in STABLE_POINTER_CODES, (
        "the macOS/Windows backends emit pointer_target_occluded but the "
        "pointer envelope does not admit it, so code_for() silently replaces it"
    )


def test_outside_substring_does_not_win_over_explicit_occlusion():
    """D78: the error text contains 'outside', which must not decide the code.

    Even without an explicit code, the message says 'outside OR covered';
    treating that as point_outside_window loses the occlusion meaning.
    """
    from target.scroll.pointer_result import code_for

    code = code_for({
        "ok": False,
        "error": "pointer point is outside or covered by another CG window",
    })
    assert code != "point_outside_window", (
        "a message that also says 'covered' was reduced to point_outside_window"
    )


def test_guarded_pointer_ignores_the_same_overlays_as_visibility_check():
    """D79: the real-click gate and the visibility check share one overlay policy."""
    import inspect

    from target.automation.macos_accessibility import MacOSAccessibilityBackend

    guard = inspect.getsource(MacOSAccessibilityBackend._guarded_pointer)
    visible = inspect.getsource(MacOSAccessibilityBackend._locked_window_visible_state)
    assert "_desktop_chrome_pids" in visible
    assert "_desktop_chrome_pids" in guard, (
        "_locked_window_visible_state exempts desktop-chrome overlays but "
        "_guarded_pointer does not: a window that verifies as unoccluded can "
        "still be refused every pointer event"
    )


def test_owner_stack_shows_a_mouse_transparent_fullscreen_cover():
    """The captured stack: an overlay covers the whole screen at a huge layer."""
    owners = _stack()["owners_front_to_back"]
    assert owners, "no owner captured at the click point"
    top = owners[0]
    assert top["owner"] == "UURemoteServer"
    assert top["rect"][:2] == [0, 0]
    # Layer ~2^31 is far above any normal window (layer 0).
    assert top["layer"] >= 2_000_000_000
    probe = next(o for o in owners if o["owner"] == "explore_probe_dialog")
    assert probe["layer"] == 0
    assert owners.index(top) < owners.index(probe)
