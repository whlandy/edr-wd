"""R53 guard: macOS AX `enabled`/`focused` must not be invented.

Live defect (D100): the generated `_ax_tree_script` read `enabled of e`
outside a System Events `tell` block, so every element raised -1728
("cannot make ... into type specifier"), the AppleScript `try` swallowed it,
and every control emitted `enabled=unknown`. `_parse_ax_tree_lines` then
mapped `unknown` to `is_enabled=True` (and `unknown` focused/selected to
False), so a genuinely disabled button (native AX `enabled=false`,
`state:changed` confirmed) was reported as enabled while the tool claimed a
hard boolean.

These tests are offline: they do not touch a live target.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from target.automation.macos_accessibility import MacOSAccessibilityBackend  # noqa: E402


def _line(**overrides) -> str:
    """One tab-separated AX tree line in the backend's documented order."""
    parts = [
        "4",            # 0 controlId
        "1",            # 1 depth
        "Window",       # 2 window title
        "AXButton",     # 3 role
        "",             # 4 subrole
        "Late Disable", # 5 title
        "",             # 6 description
        "",             # 7 value
        "probe-late",   # 8 identifier
        "false",        # 9 enabledText
        "10", "20", "100", "30",  # 10-13 rect
        "false",        # 14 focused
        "false",        # 15 selected
        "w1.4",         # 16 path
    ]
    for index, value in overrides.items():
        parts[int(index[1:])] = value
    return "\t".join(parts)


def _parse(line: str) -> dict:
    backend = object.__new__(MacOSAccessibilityBackend)
    return backend._parse_ax_tree_lines(line)[0]


def test_disabled_control_parses_false_not_true():
    assert _parse(_line())["is_enabled"] is False


def test_enabled_control_parses_true():
    assert _parse(_line(p9="true"))["is_enabled"] is True


def test_unknown_enabled_stays_undetermined():
    """The old `enabled_value != 'false'` collapsed 'unknown' to True."""
    assert _parse(_line(p9="unknown"))["is_enabled"] is None
    assert _parse(_line(p9=""))["is_enabled"] is None


def test_focused_and_selected_unknown_are_not_invented():
    control = _parse(_line(p14="unknown", p15="unknown"))
    assert control["focused"] is None
    assert control["selected"] is None


def test_ax_tree_script_wraps_enabled_read_in_tell():
    """The read must be inside `tell application "System Events"` or it raises
    -1728 and silently degrades every control to unknown."""
    backend = object.__new__(MacOSAccessibilityBackend)
    script = backend._ax_tree_script("ProbeApp", 3)
    handler = script.split("on boolText(", 1)[1].split("end boolText", 1)[0]
    assert 'tell application "System Events"' in handler, (
        "boolText must read `enabled of e` inside a System Events tell block")
    # And the tell must enclose the property read.
    tell_at = handler.index('tell application "System Events"')
    read_at = handler.index("if enabled of e")
    assert read_at > tell_at
