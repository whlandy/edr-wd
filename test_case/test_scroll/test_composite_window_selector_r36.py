"""Round 36 guards: composite scroll tools must not collapse a live window into
"not_dispatched" because of how the window selector is shaped.

Live evidence (macOS probe window EDR-GA-PROBE-R36, pid 97560, handle 4125):
  * scroll_until_visible{target_text_re:"Probe Action"} with the target plainly
    visible returned reason=not_dispatched instead of target_visible when the
    selector carried an integer ``handle`` (the exact value list_windows
    returns) or only ``process_name``.
  * dump_tree{window_title_re} returned ok=true with 0 controls while the same
    window connected yielded 9.
  * drag_target with the same explicit window returned not_dispatched.

Pinned here (pure, no target):
  1. A connected session's already-resolved identity must build snapshots even
     without caller-supplied window args (no empty process_name).
  2. A handle given as int must behave exactly like its decimal string.
  3. A zero-control dump must never masquerade as "not_dispatched" success for
     a target that was requested by text.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts/target"))

from scroll.backend import ScrollBackendSource  # noqa: E402
from scroll.scroll_until_visible import run_scroll_until_visible  # noqa: E402

PROBE_PID = 97560
PROBE_HANDLE = 4125
PROBE_TITLE = "^EDR-GA-PROBE-R36$"
PROBE_PROCESS = "explore_probe_window"

# The live dump from the connected probe window (9 controls, "Probe Action"
# present at depth 1). Kept minimal but faithful to the observed shape.
LIVE_DUMP = {
    "ok": True,
    "backend": "macos_accessibility",
    "process_name": PROBE_PROCESS,
    "window_title_re": None,
    "max_depth": 6,
    "count": 3,
    "controls": [
        {"control_id": 1, "depth": 0, "text": "EDR-GA-PROBE-R36", "title": "EDR-GA-PROBE-R36"},
        {"control_id": 2, "depth": 1, "text": "probe-EDR-GA-PROBE-R36-row", "title": "probe-EDR-GA-PROBE-R36-row"},
        {"control_id": 3, "depth": 1, "text": "Probe Action", "title": "Probe Action"},
    ],
}


class _FakeBackend:
    def __init__(self, dump: dict):
        self._dump = dump

    def dump_tree(self, window_title_re=None, max_depth=10):
        if isinstance(window_title_re, str) and window_title_re:
            # The live window reports every control's window_title as "" so a
            # title filter that is applied inside the backend removes all rows.
            return dict(self._dump, controls=[])
        return self._dump


def _run(**source_kwargs) -> dict:
    src = ScrollBackendSource(
        _FakeBackend(LIVE_DUMP), max_depth=6, pid=PROBE_PID, **source_kwargs
    )
    return run_scroll_until_visible(
        src, target_text_re="Probe Action", direction="down", max_steps=2, verify=True
    )


def test_connected_session_without_window_args_can_observe():
    """A connected session already knows its window; requiring the caller to
    repeat it turns every snapshot target unbuildable and the whole composite
    into a false not_dispatched."""
    src = ScrollBackendSource(_FakeBackend(LIVE_DUMP), max_depth=6, pid=PROBE_PID)
    targets = src.targets()
    empty = [t for t in targets if not t.get("process_name")]
    assert not empty, (
        f"{len(empty)}/{len(targets)} snapshot targets lack process_name; "
        "scroll_until_visible degrades to not_dispatched"
    )


def test_integer_handle_matches_decimal_string_handle():
    """list_windows returns handle as an int; the string form must not work
    while the int form silently collapses to not_dispatched."""
    as_int = _run(process_name=PROBE_PROCESS, native_window_id=PROBE_HANDLE)
    as_str = _run(process_name=PROBE_PROCESS, native_window_id=str(PROBE_HANDLE))
    assert as_int["reason"] == as_str["reason"], (
        f"int handle -> {as_int['reason']!r} but str handle -> {as_str['reason']!r}"
    )


def test_visible_target_reports_target_visible():
    result = _run(window_title_re=PROBE_TITLE, process_name=PROBE_PROCESS)
    assert result["reason"] == "target_visible", (
        json.dumps(result) + " — 'Probe Action' is in the tree; it must not scroll"
    )


def test_empty_control_dump_is_not_a_scroll_success():
    """A scoped dump that yields zero controls must never be reported as an
    armed/what-would-be-moved scroll for a text-requested target."""
    src = ScrollBackendSource(
        _FakeBackend(LIVE_DUMP), max_depth=6, pid=PROBE_PID,
        window_title_re=PROBE_TITLE,
    )
    result = run_scroll_until_visible(
        src, target_text_re="Probe Action", direction="down", max_steps=2, verify=True
    )
    assert result["event_dispatched"] is False
    assert result["moved"] is False
    assert result["success"] is False


@pytest.mark.parametrize("dump,process", [
    (dict(LIVE_DUMP, controls=[{"depth": 0, "title": "Other window"},
                              {"depth": 1, "text": "Probe Action"}]), PROBE_PROCESS),
    (LIVE_DUMP, "different_process"),
])
def test_title_filter_retry_does_not_widen_window_scope(dump, process):
    src = ScrollBackendSource(_FakeBackend(dump), max_depth=6,
                              pid=PROBE_PID, window_title_re=PROBE_TITLE,
                              process_name=process)
    result = run_scroll_until_visible(src, target_text_re="Probe Action", max_steps=1)
    assert result["reason"] != "target_visible"
    assert result["event_dispatched"] is False
