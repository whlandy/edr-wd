"""Replay sibling AX observations through the production parser and resolver."""
from target.automation.macos_accessibility import MacOSAccessibilityBackend
from test_case.test_macos_ax_enabled_truth_r53 import _line


def _controls():
    rows = [_line(p0=str(i), p5="Dup Action" if i < 4 else "Disabled Action",
                  p8=f"button-{i}", p9="true" if i < 4 else "false",
                  p11=str(40 * i), p16=f"w1.{i}") for i in range(1, 5)]
    return MacOSAccessibilityBackend()._parse_ax_tree_lines("\n".join(rows))


def test_duplicate_text_has_no_ambiguity_signal(monkeypatch):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "_load_ax_controls", lambda **kw: (None, _controls()))
    error, winner = backend._find_ax_control(text="Dup Action")
    assert winner is None and error["code"] == "control_ambiguous"
    assert {c["control_id"] for c in error["candidates"]} == {1, 2, 3}


def test_duplicate_geometry_collision():
    assert [c["rectangle"]["y"] for c in _controls() if c["title"] == "Dup Action"] == [40, 80, 120]


def test_disabled_control_reports_enabled():
    assert _controls()[-1]["is_enabled"] is False
