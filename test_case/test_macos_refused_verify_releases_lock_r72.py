"""Guard for D116 (round 72): refused verify must not claim the lock is held.

Round 69 encoded D116 against frozen evidence JSON
(`test_macos_lock_retained_on_refused_verify_r69.py`).  Those assertions can
never flip when the backend is fixed, so they cannot act as the counterexample
the exploration protocol requires.  This guard drives the real backend code
instead and is the one that must turn red if the fix regresses.

Contracts:
  1. `verify_window_lock` that refuses also clears the lock: it reports
     `locked: false`, a stable `code`, and keeps the refused identity in
     `released_lock`.  Before the fix it reported `locked: true` while `ok`
     was false, so a caller reading `locked` believed the target stayed locked.
  2. `get_window_lock` after such a refusal reports `locked: false`.
  3. Pointer gating (`_ensure_window_lock`) still refuses without destroying a
     lock whose identity is valid but whose window is not foreground — a
     refused click must not silently demote the next attempt to "unlocked".
  4. `activate_app` reports `restored` from what was actually observed, and
     fails with `activation_no_visible_window` when only a minimized/off-screen
     window is listed.
"""
from __future__ import annotations

from target.automation.macos_accessibility import MacOSAccessibilityBackend


class _FakeBackend(MacOSAccessibilityBackend):
    def __init__(self, frontmost: dict, listed: list[dict] | None = None) -> None:
        self._window_lock = None
        self._frontmost = frontmost
        self._listed = listed or []

    def _frontmost_window_state(self) -> dict:
        return dict(self._frontmost)

    def _activate_locked_window(self) -> dict:
        # Activation attempts but does not restore the window.
        return {"ok": True, "method": "fake_activate"}

    def list_windows(self) -> dict:
        return {"ok": True, "windows": [dict(w) for w in self._listed]}

    def _pid_for_app(self, app_name: str):
        return self._listed[0].get("pid") if self._listed else None


_LOCK = {
    "backend": "macos_accessibility",
    "process_name": "Wireshark",
    "pid": 51914,
    "handle": 3858,
    "title_re": "Wireshark",
    "strict": True,
    "snapshot": {"ok": True, "pid": 51914, "title": "Wireshark", "handle": 3858},
}

# What the foreground looks like while the locked window is minimized: same
# process, but no native handle (#205 family).
_MINIMIZED_FOREGROUND = {
    "ok": True,
    "process_name": "Wireshark",
    "pid": 51914,
    "title": "The Wireshark Network Analyzer",
}


def _locked_backend(**kwargs) -> _FakeBackend:
    backend = _FakeBackend(_MINIMIZED_FOREGROUND, **kwargs)
    backend._window_lock = dict(_LOCK)
    return backend


def test_refused_verify_reports_lock_released():
    backend = _locked_backend()
    result = backend.verify_window_lock(activate=False)
    assert result["ok"] is False
    assert result["locked"] is False, (
        "a refused verify that still says locked:true makes callers believe "
        "the target is locked; the lock has been dropped, say so"
    )
    assert result["code"] == "window_lock_mismatch"
    assert result["released_lock"]["handle"] == 3858, "refused identity stays diagnosable"
    assert result["lock"] is None


def test_refusal_clears_backend_state():
    backend = _locked_backend()
    backend.verify_window_lock(activate=True)
    assert backend.get_window_lock()["locked"] is False, (
        "a later get_window_lock must not resurrect the refused lock"
    )


def test_pointer_gating_refuses_without_dropping_the_lock():
    backend = _locked_backend()
    check = backend._ensure_window_lock()
    assert check is not None and check["ok"] is False
    assert backend.get_window_lock()["locked"] is True, (
        "a refused pointer action must not demote the session to unlocked"
    )


def test_activation_reports_restored_only_when_onscreen():
    offscreen = {
        "pid": 51914,
        "app_name": "Wireshark",
        "window_title": "The Wireshark Network Analyzer",
        "handle": None,
        "rectangle": None,
    }
    backend = _FakeBackend(_MINIMIZED_FOREGROUND, listed=[offscreen])
    result = backend.activate_app(app_name="Wireshark")
    assert result["ok"] is False
    assert result["code"] == "activation_no_visible_window"
    assert result.get("restored") is False, (
        "activation claimed success while the window never came on-screen"
    )


def test_activation_restored_when_onscreen_window_is_listed():
    onscreen = {
        "pid": 51914,
        "app_name": "Wireshark",
        "window_title": "Wireshark",
        "handle": 3858,
        "rectangle": {"x": 0, "y": 0, "w": 800, "h": 600},
    }
    backend = _FakeBackend({"ok": True, "pid": 51914, "process_name": "Wireshark"}, listed=[onscreen])
    result = backend.activate_app(app_name="Wireshark")
    assert result["ok"] is True
    assert result["restored"] is True


class _SiblingBackend(_FakeBackend):
    """Lock on window `日志中心`, process has two windows; only the sibling is
    on-screen (the exact shape of live evidence round72/E5_lock_edr.json)."""

    def __init__(self) -> None:
        super().__init__(
            {"ok": True, "process_name": "HiSecEndpoint", "pid": 36362,
             "title": "华为HiSec Endpoint", "handle": 3489},
            listed=[
                {"pid": 36362, "app_name": "HiSecEndpoint",
                 "window_title": "华为HiSec Endpoint", "handle": 3489,
                 "rectangle": {"x": 379, "y": 179, "w": 922, "h": 602}},
            ],
        )
        self._window_lock = dict(_LOCK, process_name="HiSecEndpoint", pid=36362,
                                 handle=3515, title_re="日志中心")
        # Exercise the real _activate_locked_window, not the fake shortcut.
        self._activate_locked_window = MacOSAccessibilityBackend._activate_locked_window.__get__(self)

    def list_windows(self) -> dict:
        windows = super().list_windows()["windows"]
        # The locked window (handle 3515) is minimized: listed, no handle.
        windows.append({"pid": 36362, "app_name": "HiSecEndpoint",
                        "window_title": "日志中心", "handle": None,
                        "rectangle": None})
        return {"ok": True, "windows": windows}

    def activate_app(self, app_name=None, bundle_id=None, window_timeout=5.0):
        # The process-level answer: some owned window is on-screen.
        return {"ok": True, "pid": 36362, "window_found": True, "restored": True,
                "method": "pid"}


def test_locked_window_restored_judged_against_the_lock_not_the_process():
    backend = _SiblingBackend()
    result = backend._activate_locked_window()
    assert result["restored"] is False, (
        "a sibling window of the same process being on-screen is not the "
        "locked window being restored"
    )
    assert result["code"] == "activation_no_locked_window"
    assert result["locked_window_restored"] is False
