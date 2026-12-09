"""Guard for D93 (round 50, living): coordinate-click receipts must separate
"input dispatched", "effect unknown", and "business assertion passed".

The frozen-evidence reds in `test_macos_action_receipt_loss_r50.py` (E4c/E4d)
record the historical defect shape.  This guard drives the REAL `click_at`
dispatch path — reverting the `_pointer_receipt` layer turns it red:

  1. A dispatched-but-unverified click normalizes (server.py envelope) to the
     stable code `verification_unavailable`, never `ok`.  Dispatch success is
     not effect success.
  2. A responsive frontmost click is distinguishable: a locked-window match
     reads `verification: "locked_identity_observed"` (same pid + CGWindowID);
     a same-pid-different-window reads `frontmost_pid_observed`; a
     different frontmost process reads `frontmost_mismatch`.  None of these
     may be promoted by process NAME alone (P2-5, 9th review).
  3. An unknown effect is NEVER auto-retried: exactly one OS event per call.
  4. Business assertions are not the receipt's job — the receipt reports
     dispatch + observed reachability only.
"""
from __future__ import annotations

import pytest

from target.automation.macos_accessibility import MacOSAccessibilityBackend
from target.scroll.pointer_result import (
    CODE_OK,
    CODE_VERIFICATION_UNAVAILABLE,
    normalize,
)

# Module-level dispatch helpers: `click_at` calls the GLOBAL names, so we
# monkeypatch the module attributes (the same module object the methods use).
import target.automation.macos_accessibility as _macmod

_LOCK = {
    "backend": "macos_accessibility",
    "process_name": "Calculator",
    "pid": 48806,
    "handle": 3515,
    "title_re": "Calculator",
    "strict": True,
    "snapshot": {"ok": True, "pid": 48806, "title": "Calculator", "handle": 3515},
}

_FRONTMOST_LOCKED = {
    "ok": True,
    "process_name": "Calculator",
    "pid": 48806,
    "title": "Calculator",
    # 第九轮 P2-5: the frontmost CG window IS the locked window (same pid +
    # same CGWindowID) -> the strongest receipt rung, locked_identity_observed.
    "handle": 3515,
}
_FRONTMOST_LOCKED_PID_ONLY = {
    # Same process frontmost, but the frontmost CG window is NOT the locked
    # one (a sibling window stacked above / handle unresolvable): pid matches,
    # window identity does NOT. Must read frontmost_pid_observed, and must not
    # claim the locked window's reachability.
    "ok": True,
    "process_name": "Calculator",
    "pid": 48806,
    "title": "Calculator - other window",
    "handle": 9999,
}
_FRONTMOST_SAME_NAME_DIFF_PID = {
    # A DIFFERENT process that happens to report the same name as the locked
    # one. Name equality must NOT substitute for PID/window identity -> the
    # receipt must not be promoted by the matching name.
    "ok": True,
    "process_name": "Calculator",
    "pid": 12345,
    "title": "Calculator",
}
_FRONTMOST_OTHER = {
    "ok": True,
    "process_name": "Safari",
    "pid": 99999,
    "title": "Other - Safari",
}
_FRONTMOST_DOWN = {"ok": False, "error": "frontmost window query failed"}


class _ClickBackend(MacOSAccessibilityBackend):
    """Real backend; only the frontmost observation leaf is overridden."""

    def __init__(self, frontmost: dict, dispatch_rc: int = 0) -> None:
        # __new__, not __init__: no network/ssh in construction.
        super(MacOSAccessibilityBackend, self).__init__()
        self._window_lock = dict(_LOCK)
        self._frontmost = frontmost
        self._dispatch_rc = dispatch_rc
        self.dispatch_calls = 0

    # Leaf observation only — everything else stays real code.
    def _frontmost_window_state(self) -> dict:
        return dict(self._frontmost)

    def _ensure_window_lock(self):
        # Bypass the evaluate/activate machinery: the lock is valid; the D93
        # receipt layer is what is under test.
        return None

    def _ensure_click_process(self, expected_process_name=None):
        return None

    def _guarded_pointer(self, action, points):
        return None

    # OS boundary stubs: count calls, return scripted rc (cliclick/osascript).
    def _fake_run(self, cmd, timeout=10.0):
        self.dispatch_calls += 1
        return self._dispatch_rc, "failed" if self._dispatch_rc else ""

    def _fake_run_osascript(self, script, timeout=10.0):
        self.dispatch_calls += 1
        return self._dispatch_rc, "failed" if self._dispatch_rc else ""


def _patch_dispatch(monkeypatch, backend: _ClickBackend):
    monkeypatch.setattr(_macmod, "_run", backend._fake_run)
    monkeypatch.setattr(_macmod, "_run_osascript", backend._fake_run_osascript)
    monkeypatch.setenv("EDR_WD_ALLOW_REAL_CLICKS", "1")


def _click(monkeypatch, frontmost: dict, dispatch_rc: int = 0) -> dict:
    backend = _ClickBackend(frontmost, dispatch_rc=dispatch_rc)
    _patch_dispatch(monkeypatch, backend)
    return backend.click_at(100, 200)


def test_unverified_click_normalizes_to_verification_unavailable(monkeypatch):
    """E4c shape: the app (frontmost) was NOT the locked process at dispatch —
    the click cannot read as plain success in the normalized envelope."""
    raw = _click(monkeypatch, _FRONTMOST_OTHER)
    assert raw["ok"] is True, "the OS event WAS dispatched"
    assert raw["verification"] == "frontmost_mismatch"
    assert raw["code"] == CODE_VERIFICATION_UNAVAILABLE, (
        "an unverified dispatch must carry the stable code on the payload "
        f"itself, not rely on the ok-fallback (got {raw.get('code')!r})"
    )
    env = normalize(raw, scope="window", tool="click_at")
    assert env["code"] == CODE_VERIFICATION_UNAVAILABLE
    assert env["event_dispatched"] is True
    assert env["code"] != CODE_OK


def test_unverified_click_names_the_process_that_had_frontmost(monkeypatch):
    raw = _click(monkeypatch, _FRONTMOST_OTHER)
    assert raw["observed"]["process_name"] == "Safari", (
        "the receipt must say which process actually had the frontmost "
        "window, so a caller can see the click went elsewhere"
    )
    assert raw["verification"] == "frontmost_mismatch"
    assert "frontmost" in raw["verification_note"].lower()


def test_frontmost_probe_down_is_unknown_not_failure(monkeypatch):
    """A degraded probe is `unknown` (D93), not a dispatch failure."""
    raw = _click(monkeypatch, _FRONTMOST_DOWN)
    assert raw["ok"] is True
    assert raw["verification"] == "unverified"
    assert raw["code"] == CODE_VERIFICATION_UNAVAILABLE
    assert "probe" in raw["verification_note"].lower()


def test_responsive_frontmost_click_is_distinguishable(monkeypatch):
    raw = _click(monkeypatch, _FRONTMOST_LOCKED)
    # 第九轮 P2-5: frontmost CG window == locked window -> the strongest
    # rung (pid + CGWindowID both matched), not the old blanket
    # "frontmost_observed".
    assert raw["verification"] == "locked_identity_observed"
    assert raw["observed"]["pid"] == 48806
    assert raw["observed"]["process_name"] == "Calculator"
    assert raw.get("code") is None or raw.get("code") == CODE_OK, (
        "a reachability-observed click may still read ok at the raw layer; "
        "the P0.3 invariant forbids calling it a *business* success, which is "
        "the assertion layer's job"
    )
    # Still never claims business success at this layer.
    assert normalize(raw, scope="window", tool="click_at")["code"] == CODE_OK
    # And the two shapes are byte-distinguishable (the r50 E4c==E4d defect).
    other = _click(monkeypatch, _FRONTMOST_OTHER)
    assert raw["verification"] != other["verification"]
    assert raw.get("code") != other.get("code") or (
        raw.get("verification") != other.get("verification"))


# ---- 第九轮 P2-5: 进程名不能替代 PID / 窗口身份 ----------------------
# The old receipt promoted a match on "same process NAME" to
# frontmost_observed, and could not tell "same process" from "the locked
# WINDOW". The ladder splits those: window-identity match is the only
# receipt that may read locked_identity_observed; a same-pid-but-different
# window is frontmost_pid_observed (window reachability unproven); a
# same-NAME-different-PID process must NOT be promoted at all.


def test_same_pid_different_window_is_not_locked_identity(monkeypatch):
    """Same process frontmost, but the frontmost CG window is NOT the locked
    one (a sibling stacked above / handle differs). pid matches, window
    identity does not -> frontmost_pid_observed, and the receipt must not
    claim the locked window was reached."""
    raw = _click(monkeypatch, _FRONTMOST_LOCKED_PID_ONLY)
    assert raw["verification"] == "frontmost_pid_observed", raw["verification"]
    assert raw["observed"]["pid"] == 48806
    # The honest note must say the window identity was NOT matched.
    assert "not matched" in raw["verification_note"].lower()
    assert raw["verification"] != "locked_identity_observed"


def test_same_name_different_pid_not_promoted_by_name(monkeypatch):
    """A different process that merely reports the same NAME as the locked
    one must not be promoted to a verified match — name equality alone is
    not PID/window identity. The receipt reads a mismatch (not frontmost_pid /
    not locked_identity) and names the observed process."""
    raw = _click(monkeypatch, _FRONTMOST_SAME_NAME_DIFF_PID)
    assert raw["verification"] == "frontmost_mismatch", raw["verification"]
    # Same name, but a different pid -> NOT frontmost_pid_observed.
    assert raw["observed"]["process_name"] == "Calculator"
    assert raw["observed"]["pid"] == 12345
    assert "12345" != "48806"


def test_unknown_effect_is_never_auto_retried(monkeypatch):
    """D93: no automatic retry of a click whose effect is unknown."""
    raw = _click(monkeypatch, _FRONTMOST_OTHER)
    assert raw["ok"] is True
    # _click uses a fresh backend per call; assert on the backend's counter
    # by driving the real method directly again.
    backend = _ClickBackend(_FRONTMOST_OTHER)
    _patch_dispatch(monkeypatch, backend)
    backend.click_at(100, 200)
    assert backend.dispatch_calls == 1, (
        f"one unknown-effect click must dispatch exactly once, got "
        f"{backend.dispatch_calls} OS calls"
    )


def test_osascript_fallback_gets_the_same_receipt(monkeypatch):
    """The osascript path must not skip the verification layer."""
    backend = _ClickBackend(_FRONTMOST_OTHER, dispatch_rc=1)
    monkeypatch.setattr(_macmod, "_run", backend._fake_run)
    # osascript succeeds even though cliclick "failed":
    monkeypatch.setattr(_macmod, "_run_osascript",
                        lambda script, timeout=10.0: (0, ""))
    monkeypatch.setenv("EDR_WD_ALLOW_REAL_CLICKS", "1")
    raw = backend.click_at(100, 200)
    assert raw["ok"] is True
    assert raw["method"] == "osascript"
    assert raw["verification"] == "frontmost_mismatch"
    assert raw["code"] == CODE_VERIFICATION_UNAVAILABLE


def test_no_dispatch_failure_means_no_receipt_layer(monkeypatch):
    """Both tools failed: honest failure, no verification field pretending
    anything was dispatched."""
    raw = _click(monkeypatch, _FRONTMOST_LOCKED, dispatch_rc=1)
    assert raw["ok"] is False
    assert "verification" not in raw
    env = normalize(raw, scope="window", tool="click_at")
    assert env["event_dispatched"] is False
