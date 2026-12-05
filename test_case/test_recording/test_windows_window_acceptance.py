"""Verify acceptance outcomes without claiming live Windows coverage."""

import sys
from types import SimpleNamespace

import pytest

from scripts.windows_window_acceptance import evaluate_observation, probe_binding, summarize

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("windows, observed_ns, hook_verified, expected_outcome", [
    ([(42, 10), (43, 10)], 110_000_000, True, "pass"),
    ([(42, 10)], 120_000_000, True, "miss"),
    ([(42, 99), (43, 10)], 120_000_000, True, "wrong_window"),
    ([(42, 10), (43, 10)], 210_000_000, True, "stale_window"),
    ([(42, 10), (43, 10)], 120_000_000, False, "error"),
])
def test_acceptance_distinguishes_misses_wrong_owners_stale_and_poll_fallback(
        windows, observed_ns, hook_verified, expected_outcome):
    result = {"found": True, "windows": [{"handle": handle, "owner_handle": owner}
                                        for handle, owner in windows]}
    opened = {"began_ns": 100_000_000, "at_ns": 115_000_000,
              "handles": [42, 43], "owners": {"42": 10, "43": 10}}
    row = evaluate_observation(result, opened, {"at_ns": 200_000_000}, observed_ns,
                               50_000_000, 250_000_000, hook_verified=hook_verified)
    assert row["outcome"] == expected_outcome
    assert row["detection_ms"] == (0 if expected_outcome == "pass" else None)
    summary = summarize([row])
    assert summary["outcomes"][expected_outcome] == 1
    assert summary["wait_ms_p95"] == 200


def test_binding_probe_catches_same_title_sibling_substitution_and_releases_fixture(monkeypatch):
    caption = "test dialogs"
    windows = [{"handle": i, "process_id": 12, "title": caption} for i in (42, 43)]
    result = {"ok": True, "windows": windows}

    class Backend:
        def connect_window_identity(self, handle, pid, timeout):
            return {"ok": True, "handle": handle, "pid": pid}

        def lock_window(self, **kwargs):
            return {"ok": True, "lock": {"handle": 42, "pid": 12}}

        def unlock_window(self):
            calls.append("unlock")

        def list_windows(self):
            return result

        def is_window_open(self, **kwargs):
            return result

        def wait_window(self, **kwargs):
            return result

    calls = []
    monkeypatch.setitem(sys.modules, "target.automation.windows_pywinauto",
                        SimpleNamespace(WindowsPywinautoBackend=Backend))
    fixture = SimpleNamespace(send=lambda **message: calls.append(message["action"]),
                              receive=lambda _: {"handles": [42, 43]})
    assert probe_binding(fixture, caption, 12) == {
        "ok": False, "public_inventory_ok": True, "lock_results": ["pass", "wrong_window"],
    }
    assert calls == ["launch", "unlock", "unlock", "release"]
