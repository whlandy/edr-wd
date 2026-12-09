"""Guard: the API-driven region-assertion flow has no arm step and folds its
own stable codes into ``recording_internal_error``.

Found live in exploration round 45 (2026-12-05, macOS :8766 + Windows 11.26):

1. ``region_state_query`` on both platforms reports ``armed:false`` with no
   active region flow, and every post-arm tool
   (``region_update_action`` / ``region_toggle_action`` /
   ``region_confirm_action``) refuses with the stable
   ``region_session_inactive`` code. That refusal is correct — but there is
   no MCP tool that can ever arm the flow. The only arm path is the Tk
   panel's Ctrl+Shift+Q hotkey
   (``recorder_panel._on_region_hotkey`` → ``_request("region_assertion")``),
   which routes only inside the panel process. ``apply_ui_request`` is called
   by ``server.py`` for exactly the five exposed region tools; never for
   ``region_assertion``. So the five API tools are dead ends by
   construction: an agent can query "not armed" and be refused forever.

2. ``region_save_action`` turns a caller-supplied non-object draft into
   ``{"code": "recording_internal_error"}`` instead of a stable
   ``recording_assertion_invalid`` — the handler authors
   ``ValueError("draft_must_be_json_object")`` but the
   ``except Exception`` path keeps only ``str(exc)``. A missing draft
   correctly yields ``region_draft_missing``; the non-object case does not.

Neither is fixed by the design doc yet: 06 §"batch 2" lists "MCP 通路接线
server.py/mcp_runtime.py" as still in progress, so the arm gap is a known
incomplete delivery — but a plan that exposes five tools and no arm step is
still a foot-gun, and the save-path code folding is a genuine
stable-error-code regression on top of the D29 family.
"""

from __future__ import annotations

import inspect

import pytest

from target.recording.service import error_result
from target.recording.models import RecordingModelError


def _server_source() -> str:
    import target.server as server_module

    return inspect.getsource(server_module)


def test_no_mcp_tool_arms_region_flow():
    """No exposed region_* tool routes to the arm step, so armed:true is
    unreachable through MCP."""
    source = _server_source()
    # The arm route is region_assertion; it must not appear in server.py at
    # all (if it does, this test should be rewritten to follow the new path).
    assert '"region_assertion"' not in source, (
        "server.py now routes region_assertion; the arm-gap guard must be "
        "rewritten to test the new entry rather than removed"
    )
    # The five exposed tools exist and are only post-arm or state reads.
    for name in (
        "region_state_query",
        "region_update_action",
        "region_toggle_action",
        "region_confirm_action",
        "region_save_action",
    ):
        assert f'name="{name}"' in source, f"{name} missing from server.py"


def test_region_state_query_reports_unarmed_without_controller():
    from target.recording.ui_controller import RecorderUIController

    source = inspect.getsource(RecorderUIController._region_state)
    assert '"armed": False' in source or "'armed': False" in source


def test_save_non_object_draft_keeps_stable_code():
    """A non-object draft is the handler's own ValueError; it must not be
    reported as recording_internal_error."""
    # This is what server.region_save_action does today.
    folded = error_result(ValueError("draft_must_be_json_object"))
    assert folded.get("code") != "recording_internal_error", (
        "non-object draft folds to recording_internal_error; the handler "
        "authored draft_must_be_json_object and must surface it as a stable "
        "recording_assertion_invalid code"
    )


def test_missing_draft_still_stable():
    """Control: the existing stable path must keep working."""
    result = error_result(
        RecordingModelError("region_draft_missing", "x", path="draft"))
    assert result["code"] == "region_draft_missing"
    assert result["path"] == "draft"
