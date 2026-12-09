"""Guard for round-41 AX read gaps on a rapidly-updating control.

Live finding (macOS, workspace server :8767, probe `explore_probe_r41`): the
backend's AppleScript tree walk intermittently returns an *entirely blank*
row for a label whose text changes every second. Every attribute of that one
element comes back empty — role, title, value, identifier, enabled, frame —
while the static sibling label and the buttons in the same window are always
complete. The element itself has `AXIdentifier=probe-async-label` in native
AppKit; only the aggregate walk loses it.

Measured live over 25 consecutive walks:

    ticking label  probe-async-label : 2 / 25 walks blank  (~8 %)
    sparse  label  probe-state-label : 0 / 25
    static  button probe-toggle      : 0 / 25

Repro shape captured in `recordings/exploration/evidence/round41/`:
`AX_raw_clean.txt` (good walk) and `AX_raw_dropped.txt` (same window, the
ticking label's row empty). These tests use only the raw text, so they run
offline and pin the *observable contract*: a tree dump must not silently
report a live control as anonymous.

The fix belongs upstream in the walker (retry/steady-read a row whose role is
empty, or read by explicit element reference). Until then the guard stays red.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "recordings" / "exploration" / "evidence" / "round41"


def _rows(path: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in path.read_text().splitlines():
        if "\t" not in line:
            continue
        parts = line.split("\t")
        if len(parts) < 17:
            continue
        out[parts[16]] = parts
    return out


def test_clean_walk_carries_the_ticking_label_identity():
    """Baseline: the captured good walk resolves the ticking label normally."""
    rows = _rows(EVIDENCE / "AX_raw_clean.txt")
    row = rows["w1.1"]
    assert row[3] == "AXStaticText"
    assert row[8] == "probe-async-label"


def test_partial_read_gap_is_not_silently_accepted_as_a_control():
    """D80: a control whose AXIdentifier and frame failed to read must be
    visible as a read gap, not a real nameless control.

    The captured bad walk returns w1.1 with role and title intact but
    `AXIdentifier` empty and a blank frame, while the same element natively
    exposes `AXIdentifier=probe-async-label`. A selector by identifier misses
    it, and `is_visible` collapses to False — with no marker saying the read
    failed. The guard accepts a repaired walk (identifier or rect present) or a
    row explicitly flagged as incomplete; it fails a quiet empty-identity row.
    """
    from target.automation.macos_accessibility import MacOSAccessibilityBackend

    backend = MacOSAccessibilityBackend()
    controls = backend._parse_ax_tree_lines((EVIDENCE / "AX_raw_dropped.txt").read_text())
    row = {c["path"]: c for c in controls}["w1.1"]
    resolved = bool(row.get("automation_id")) and row.get("rectangle") is not None
    flagged = bool(row.get("read_gap")) or bool(row.get("incomplete"))
    assert resolved or flagged, (
        "the ticking label came back with no identifier and no rectangle, "
        "unmarked; an identifier selector silently misses it and "
        "is_visible reads False as if the control were absent"
    )


def test_sibling_controls_survive_the_same_walk():
    """The bad walk still has complete siblings — the loss is local."""
    rows = _rows(EVIDENCE / "AX_raw_dropped.txt")
    assert rows["w1.1"][8] == ""           # ticking label lost its identifier
    assert rows["w1.1"][10:14] == ["", "", "", ""]   # and its frame
    assert rows["w1.2"][8] == "probe-state-label"
    assert rows["w1.3"][8] == "probe-toggle"
    assert rows["w1.4"][8] == "probe-late-disable"
