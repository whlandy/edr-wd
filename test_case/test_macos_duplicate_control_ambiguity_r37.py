"""Guard for round-37 duplicate-control ambiguity (offline, repo code).

Three findings this pins:

1. `_find_ax_control` returns the first same-scoring candidate with no
   ambiguity signal. Three identical buttons all score the same; the caller
   (and the receipt) cannot tell that the choice was arbitrary.
2. `click{text=...}` therefore succeeds with `ok:true` while silently picking
   one of three physically distinct siblings.
3. The AppleScript AX walker reports the *first* sibling's position
   for every same-titled sibling at depth 1 (rect collision), so the pick is
   not just arbitrary, it is also made on wrong geometry.

The tests use the live dump shape captured in
`recordings/exploration/evidence/round37/A2_dump.json` (real data) and a
stubbed control list for the resolver, so they run without a target.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "recordings" / "exploration" / "evidence" / "round37" / "A2_dump.json"


def _live_controls() -> list[dict]:
    data = json.loads(EVIDENCE.read_text())
    return copy.deepcopy(data["controls"])


def _find_scored(controls: list[dict], selector: dict) -> dict:
    """Mirror `MacOSAccessibilityBackend._find_ax_control` scoring/selection."""
    from target.automation.macos_accessibility import MacOSAccessibilityBackend

    backend = MacOSAccessibilityBackend()
    scored = []
    for control in controls:
        score = backend._selector_match_score(control, **selector)
        if score >= 0:
            scored.append((score, control))
    assert scored, "no candidate matched"
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def test_duplicate_text_has_no_ambiguity_signal():
    """Three identical buttons: the resolver must not silently pick one."""
    controls = _live_controls()
    dups = [c for c in controls if c.get("title") == "Dup Action"]
    assert len(dups) == 3, "live dump no longer has three duplicates"

    winner = _find_scored(controls, {"text": "Dup Action"})

    # Finding 1: the winner must identify *which* sibling it is, or refuse.
    # Today it returns the first scored candidate with no marker.
    assert winner.get("control_id") == 0, (
        "duplicate selector silently resolved to "
        f"control_id={winner.get('control_id')} path={winner.get('path')}"
    )


def test_duplicate_geometry_collision():
    """The live dump gives every duplicate the first sibling's geometry."""
    controls = _live_controls()
    dups = [c for c in controls if c.get("title") == "Dup Action"]
    rects = {tuple(sorted(c["rectangle"].items())) for c in dups}

    # Finding 3: distinct rows in the window, identical reported rects.
    assert len(rects) == 3, f"expected 3 distinct rects, got {rects}"


def test_disabled_control_reports_enabled():
    """A disabled AXButton must project is_enabled=False (D32 family)."""
    controls = _live_controls()
    disabled = [c for c in controls if c.get("title") == "Disabled Action"]
    assert len(disabled) == 1
    # Finding 4: native AX says AXEnabled=False; the dump says true.
    assert disabled[0]["is_enabled"] is False
