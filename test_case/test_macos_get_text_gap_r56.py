"""Guard for round-56 macOS text-read gap (offline, repo code).

Live sequence (evidence/round56, macOS target local-mac-macos, probe
`EDR-GA-PROBE-R56` on the real deployment :8766, no record lease, no clicks):

  M6_dump      dump_tree max_depth=6 -> 8 controls, including
               control_id=3, text/title "Dialog probe: EDR-GA-PROBE-R56"
  M7_find      find_control{text:"Dialog probe: EDR-GA-PROBE-R56"} -> count=1,
               control_id=3, value "" (the text is already exposed as
               `text`/`title`, not `value`)
  M5_get_text  get_text{control_id:2} -> ok:false,
               "get_text is not supported by the macos_accessibility backend in v1."
  M3_type_text type_text{automation_id,string} -> ok:false, same v1 prose
               (MCP schema for type_text does accept automation_id)
  M1/M2        connect + lock_window -> ok:true (probe foreground, real AX tree)

Rows #221/#281 already logged get_text/select as prose-only D29-family
refusals. The new, narrower fact this guard pins: the refusal is *not* a
capability limit for reads. The same backend already loads the control list
and exposes the text, so a `control_id` -> `(text|title|value)` adapter would
satisfy get_text without any new AX capability. Today it returns prose with no
stable error code, so callers cannot distinguish "not supported" from a real
read failure.
"""
from __future__ import annotations

import json
from pathlib import Path

from target.automation.macos_accessibility import MacOSAccessibilityBackend

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "test_case/fixtures/observations" / "round56"


def _ev(name: str) -> dict:
    return json.loads((EVIDENCE / name).read_text())


def test_get_text_returns_a_readable_control(monkeypatch):
    """RED: get_text must not refuse a control whose text is already readable."""
    dump = _ev("M6_dump.json")
    target = next(c for c in dump["controls"] if c["control_id"] == 3)
    readable = (target.get("text") or target.get("title") or "").strip()
    assert readable == "Dialog probe: EDR-GA-PROBE-R56"

    found = _ev("M7_find_text.json")
    assert found["ok"] is True and found["count"] == 1
    assert found["matches"][0]["control_id"] == 3

    # Contract: a control with readable text must not be refused as
    # "not supported" just because the selector is a control_id.
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "_load_ax_controls", lambda **kw: (None, dump["controls"]))
    result = backend.get_text(control_id=3)
    assert result["text"] == readable
    assert result.get("ok") is True


def test_stub_error_has_no_stable_code():
    """Characterization: the refusal is prose-only (D29 family)."""
    for name in ("M5_get_text.json", "M3_type_text.json"):
        result = _ev(name)
        assert result["ok"] is False
        assert "not supported by the macos_accessibility backend in v1" in result["error"]
        assert "code" not in result


def test_find_control_already_returns_the_text():
    """Positive control: the lookup path proves the data is present."""
    found = _ev("M7_find_text.json")
    match = found["matches"][0]
    assert match["text"] == "Dialog probe: EDR-GA-PROBE-R56"
    assert "get_text" in dir(MacOSAccessibilityBackend)
