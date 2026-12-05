import pytest

from target.automation.macos_accessibility import MacOSAccessibilityBackend


pytestmark = pytest.mark.unit


def _control(control_id: int, path: str, rect: dict) -> dict:
    return {
        "control_id": control_id,
        "depth": len(path.split(".")) - 1,
        "window_title": "",
        "role": "",
        "class_name": "",
        "subrole": "",
        "title": "missing value",
        "text": "missing value",
        "description": "",
        "value": "",
        "automation_id": "",
        "identifier": "",
        "is_enabled": True,
        "is_visible": True,
        "rectangle": rect,
        "focused": False,
        "selected": False,
        "checked": None,
        "path": path,
        "protected": False,
    }


def _rect(x: int, y: int, w: int, h: int) -> dict:
    return {"x": x, "y": y, "w": w, "h": h}


# Live shape observed 2026-12-05 on HiSecEndpointExtApp (pid 50227, h=3832).
# Eight controls share the label "missing value"; every one of them scores 535
# under `_selector_match_score` (exact title 500 + rect 25 + enabled 10).
EXTAPP_DUPLICATES = [
    _control(3, "w1.2", _rect(288, 640, 287, 136)),
    _control(4, "w1.2.1", _rect(288, 640, 287, 136)),
    _control(5, "w1.2.2", _rect(558, 639, 18, 138)),
    _control(6, "w1.3", _rect(206, 521, 12, 14)),
    _control(7, "w1.4", _rect(246, 521, 12, 14)),
    _control(8, "w1.4.1", _rect(245, 520, 14, 16)),
    _control(9, "w1.4.1.1", _rect(245, 520, 14, 16)),
    _control(10, "w1.5", _rect(226, 521, 12, 14)),
]


def test_click_target_refuses_when_several_controls_tie(monkeypatch):
    """D30: `click_target` must not silently pick the first of N equally-scored controls.

    Reproduced live 2026-12-05. `find_control(text="missing value")` correctly
    returned all 8 matches, but `click_target` with the same selector returned
    `ok:true` and reported `matched_control.control_id == 3` — the first tie in
    tree order — with no ambiguity signal, no candidates, and no refusal. The
    same happened on Calculator (36 ties, winner cid 2).

    `docs/architecture/03-desktop-record-script-golden-replay-design.md` §8.2:
    "任何层级匹配多个控件都返回 `target_ambiguous`，不能使用第一个匹配项" and the
    acceptance list item 6: "intentionally duplicate control 时以 ambiguous
    失败，绝不点第一个". The Windows backend honours this with
    `control_ambiguous`; the macOS backend does not.
    """
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "_connected_process_name", lambda: "HiSecEndpointExtApp")
    monkeypatch.setattr(
        backend, "_load_ax_controls", lambda **kw: (None, list(EXTAPP_DUPLICATES))
    )

    result = backend.click_target(
        text="missing value", expected_process_name="HiSecEndpointExtApp"
    )

    assert result.get("ok") is False, (
        "click_target resolved an 8-way tie to one control; expected a refusal, "
        f"got {result.get('matched_control', {}).get('control_id')!r} / {result!r}"
    )
    assert result.get("code") in {"control_ambiguous", "target_ambiguous"}, (
        f"expected an ambiguity code, got {result.get('code')!r}"
    )
    candidates = result.get("candidates") or []
    assert len(candidates) == 8, (
        f"refusal must enumerate the 8 tied candidates, got {len(candidates)}"
    )


def test_click_target_still_clicks_a_unique_match(monkeypatch):
    """Positive control: a single match must still resolve and dispatch.

    Without this, a blanket refusal would also satisfy the negative test.
    """
    backend = MacOSAccessibilityBackend()
    unique = [_control(2, "w1.1", _rect(363, 599, 137, 22))]
    unique[0]["title"] = unique[0]["text"] = "Install Extension"
    monkeypatch.setattr(backend, "_connected_process_name", lambda: "HiSecEndpointExtApp")
    monkeypatch.setattr(backend, "_load_ax_controls", lambda **kw: (None, unique))

    result = backend.click_target(
        text="Install Extension", expected_process_name="HiSecEndpointExtApp"
    )

    assert result.get("ok") is True, f"unique match was refused: {result!r}"
    assert result.get("matched_control", {}).get("control_id") == 2


def test_find_control_reports_the_duplicate_set(monkeypatch):
    """`find_control` must keep returning every match — it is how a caller learns
    the selector is ambiguous before trying to act on it.
    """
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "_connected_process_name", lambda: "HiSecEndpointExtApp")
    monkeypatch.setattr(
        backend, "_load_ax_controls", lambda **kw: (None, list(EXTAPP_DUPLICATES))
    )

    result = backend.find_control(text="missing value")

    assert result.get("ok") is True
    assert result.get("count") == 8
