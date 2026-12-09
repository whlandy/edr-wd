"""Windows semantic typing must not look up the input as a window title."""
import sys
from types import SimpleNamespace

import pytest

import action_dispatcher as ad

pytestmark = pytest.mark.unit


@pytest.fixture
def gui(monkeypatch):
    if not hasattr(sys.modules.get("pywinauto"), "Application"):
        monkeypatch.setitem(sys.modules, "pywinauto", SimpleNamespace(
            Application=object, timings=SimpleNamespace(), mouse=SimpleNamespace()))
    from pywinauto_client import WindowsGUI
    client = WindowsGUI.__new__(WindowsGUI)
    client.backend = "uia"
    client.app = object()
    return client


@pytest.mark.parametrize("hint,expected", [
    ({"control_id": 15, "automation_id": "15", "text": "ignored"},
     {"control_id": 15, "automation_id": "15"}),
    ({"automation_id": "input"}, {"automation_id": "input"}),
    ({"control_id": 15}, {"control_id": 15}),
    ({"control_id": True}, None),
    ({"text": "untrusted"}, None),
    (None, None),
])
def test_semantic_text_uses_only_stable_hint_ids(monkeypatch, hint, expected):
    calls = []
    backend = SimpleNamespace(backend_kind="windows_pywinauto",
                              type_text=lambda **kw: calls.append(kw) or {"ok": True})
    monkeypatch.setattr(ad.runtime, "_current_backend_factory", lambda: backend)
    args = {"text": "-R80-APPEND"}
    receipt = ad.dispatch("gui.type_text", args=args, has_window_lock=True,
                          target_ref={"snapshot_id": "OBS-test", "selector_hint": hint})
    assert args == {"text": "-R80-APPEND"}
    if expected is None:
        assert receipt.code == "missing_selector_hint"
        assert calls == []
    else:
        assert receipt.ok
        assert calls == [{**args, **expected}]


def test_missing_control_resolves_once_without_click(gui):
    events = []

    class Missing:
        def wrapper_object(self):
            events.append("resolve")
            raise LookupError()

        def click_input(self):
            events.append("click")

    gui.main_window = SimpleNamespace(child_window=lambda **kw: Missing())
    result = gui.type_text(control_id=15, string="sample")
    assert not result["ok"]
    assert events == ["resolve"]


def test_exact_bind_keeps_child_lookup_and_both_ids(gui, monkeypatch):
    import pywinauto_client as client
    events = []
    edit = SimpleNamespace(set_edit_text=lambda text: events.append(text))
    spec = SimpleNamespace(child_window=lambda **kw: events.append(kw) or
                           SimpleNamespace(wrapper_object=lambda: edit))
    app = SimpleNamespace(window=lambda **kw: events.append(kw) or spec)
    monkeypatch.setattr(client, "Application", lambda **kw: SimpleNamespace(connect=lambda **kw: app))
    gui._desktop_windows_for_pid = lambda pid: [
        SimpleNamespace(handle=42, window_text=lambda: "probe")]
    assert gui.connect_by_window(42, 123)["ok"]
    assert gui.type_text(control_id=15, automation_id="15", string="sample")["ok"]
    assert events == [{"handle": 42}, {"control_id": 15, "auto_id": "15"}, "sample"]
