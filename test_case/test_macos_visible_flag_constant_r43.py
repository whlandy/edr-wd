"""Guard for round-43: macOS `visible` is a constant, never derived.

Live finding (macOS, deployed server :8766, round 43):

  * `list_windows` returned 37 rows, all `visible: true`. Eight of them had
    no CG handle and no rectangle at all — non-physical / orphan System
    Events rows — yet were still reported visible.
  * Control trees report `is_visible: true` for every control (75/75 on the
    EDR log center, 9/9 on a probe window), including controls that were
    fully covered by other windows at capture time.

Root cause (source-level, `target/automation/macos_accessibility.py`):

  * `:800`  System Events rows: `"visible": True`
  * `:991`  CGWindowList rows:    `"visible": True`
  * `:2575` controls:             `"is_visible": rect is not None`

So `visible` carries no information: it is either a literal or a proxy for
"has a rectangle", and neither reflects whether a user can actually see the
window/control. Contrast the Windows backend, which reports real `is_enabled`
(round 43: Chrome Forward button reported disabled) and derives visibility
from UIA.

These tests pin the observable contract using the captured live evidence, so
they run offline. They fail until `visible` is derived (CG on-screen bounds /
`AXHidden` / occlusion) or the field is documented as a presence proxy and no
longer presented as visibility.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "recordings" / "exploration" / "evidence" / "round43"
SOURCE = REPO / "scripts/target" / "automation" / "macos_accessibility.py"


def _listed_windows():
    from unittest.mock import patch
    from target.automation import macos_accessibility as mac
    backend = mac.MacOSAccessibilityBackend()
    with patch.object(mac, "_run_osascript", return_value=(0, "Probe\t42\tHidden")), \
            patch.object(backend, "_list_windows_cg", return_value=[]):
        return backend.list_windows()["windows"]


def test_rows_without_handle_or_rectangle_are_not_reported_visible():
    """A window row with no CG handle and no rectangle has no evidence that it
    is on screen. Reporting it `visible: true` makes a caller that filters on
    `visible` (e.g. picking an interactive target) select a phantom row."""
    rows = _listed_windows()
    unbacked = [w for w in rows if w.get("handle") is None and w.get("rectangle") is None]
    assert unbacked, "expected the captured inventory to contain handle-less rows"
    offenders = [w.get("title") for w in unbacked if w.get("visible") is True]
    assert not offenders, (
        f"{len(offenders)} window row(s) claim visible:true with no handle and no "
        f"rectangle: {offenders[:5]}"
    )


def test_visible_flag_is_derived_not_a_literal():
    """`visible` must come from an observation (CG on-screen state, AXHidden,
    occlusion), not a hardcoded literal in the inventory builders."""
    text = SOURCE.read_text()
    # The two inventory builders that emit window rows.
    literals = re.findall(r'^\s*"visible":\s*True,\s*$', text, flags=re.MULTILINE)
    assert len(literals) == 0, (
        f'found {len(literals)} hardcoded `"visible": True` window row(s) in '
        f"{SOURCE.name}; visible must be observed, not assumed"
    )


def test_control_is_visible_is_not_merely_has_rectangle():
    """`is_visible` == `rect is not None` cannot distinguish an occluded control
    from a visible one; a click guard keyed on it would act on covered controls."""
    text = SOURCE.read_text()
    assert '"is_visible": rect is not None' not in text, (
        "control is_visible is still defined as `rect is not None`; a control "
        "with a rectangle but fully covered is reported visible"
    )
