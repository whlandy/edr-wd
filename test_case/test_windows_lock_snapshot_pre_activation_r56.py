"""Guard for round-56 defect D103: Windows lock snapshot taken before activation.

Live sequence (evidence/round56, Windows target 11.26-desktop-s917l7s-win10):

  Settings (UWP, ApplicationFrameHost.exe, h=196724) was maximized out of band
  (Win32 ShowWindow SW_MAXIMIZE). True native geometry then measured via an
  independent user32 GetWindowRect probe: (-8,-8) 2566x1329, IsZoomed=True.

  W15b connect{handle,pid,process_name} + lock_window{}:
      lock.snapshot.rectangle = (-8,-8) 2566x1329   (maximized, pre-activation)
      verify.ok = True, locked = True, degraded = True
      verify.activation = {ok: true, method: "pywinauto.set_focus"}

  W15c GetWindowRect immediately after the lock:
      (77,83) 516x541, IsZoomed=False              (restore() un-maximized it)

Defect: `lock_window` snapshotted the connected window rect before calling
`_activate_locked_window()` (pywinauto `restore()` + `set_focus()`), and
`verify_window_lock` matched only pid/process/title — never the rectangle — so
an `ok:true / locked:true` lock kept pre-activation geometry.

Fix under test: every successful verification re-reads the connected window
and refreshes `lock.snapshot` to the live rect, recording the change under
`geometry_refreshed` (and a bounded `geometry_history`). A failed verification
still leaves the lock untouched, and a refusal still surfaces its own code.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "recordings" / "exploration" / "evidence" / "round56"

if "pyautogui" not in sys.modules:  # Windows-only dep, absent on macOS dev hosts
    _pag = sys.modules.setdefault("pyautogui", type("pyautogui_stub", (), {})())
    for _name in ("moveTo", "scroll", "doubleClick", "rightClick", "middleClick", "dragTo"):
        setattr(_pag, _name, lambda *a, **k: None)

from target.automation.windows_pywinauto import WindowsPywinautoBackend  # noqa: E402

MAXIMIZED = {"x": -8, "y": -8, "w": 2566, "h": 1329}
RESTORED = {"x": 77, "y": 83, "w": 516, "h": 541}


def _ev(name: str) -> dict:
    return json.loads((EVIDENCE / name).read_text())


def _state(rect, handle=196724, pid=6028, process_name="ApplicationFrameHost.exe",
           title="Settings", source="pywinauto_active"):
    return {
        "ok": True,
        "handle": handle,
        "title": title,
        "pid": pid,
        "process_name": process_name,
        "rectangle": dict(rect),
        "source": source,
    }


def _backend(connected, active):
    """Backend without pywinauto: only the states lock/verify consult."""
    impl = WindowsPywinautoBackend.__new__(WindowsPywinautoBackend)
    impl._connected_window_state = lambda: connected
    impl._active_window_state = lambda: active
    impl._activate_locked_window = lambda: {"ok": True, "method": "test"}
    impl._headless_lock_ownership = lambda lock: {"ok": True, "handle": lock["handle"],
                                                  "pid": lock["pid"], "source": "test"}
    impl._locked_window_still_exists = lambda: {"ok": True, "window": {"handle": 196724}}
    impl._window_lock = None
    return impl


def _restoring_backend(rects, active_rect=RESTORED):
    """Connected state walks `rects` in order; activation restores the window.

    The live sequence is: connected reads the maximized rect, `restore()` runs
    inside activation, and every later read sees the restored rect.
    """
    calls = {"n": 0}

    def connected():
        i = min(calls["n"], len(rects) - 1)
        calls["n"] += 1
        return _state(rects[i])

    impl = _backend(None, _state(active_rect))
    impl._connected_window_state = connected
    return impl


def _lock_from(impl, activate=True, strict=True):
    return impl.lock_window(strict=strict, activate=activate)


def test_lock_snapshot_describes_live_window_after_activation():
    """RED before fix: activation un-maximized the window after the snapshot."""
    impl = _restoring_backend([MAXIMIZED, RESTORED])
    out = _lock_from(impl)
    assert out["ok"] is True
    assert out["lock"]["snapshot"]["rectangle"] == RESTORED
    assert out["verify"]["geometry_refreshed"] == {"previous": MAXIMIZED, "current": RESTORED}


def test_lock_geometry_reported_normally_when_unchanged():
    """Positive control: no geometry change means no refresh bookkeeping."""
    impl = _backend(_state(RESTORED), _state(RESTORED))
    out = _lock_from(impl)
    assert out["ok"] is True
    assert "geometry_refreshed" not in out["verify"]
    assert out["lock"].get("geometry_history") is None


def test_verify_refreshes_stale_lock_geometry():
    """A lock whose window moved after locking is re-read by verify."""
    impl = _backend(_state(RESTORED), _state(RESTORED))
    impl._window_lock = {
        "backend": "windows_pywinauto",
        "title_re": "^Settings$",
        "process_name": "ApplicationFrameHost.exe",
        "pid": 6028,
        "handle": 196724,
        "strict": False,
        "snapshot": _state(MAXIMIZED),
    }
    out = impl.verify_window_lock(activate=False)
    assert out["ok"] is True
    assert out["lock"]["snapshot"]["rectangle"] == RESTORED
    assert out["geometry_refreshed"]["previous"] == MAXIMIZED
    assert impl.get_window_lock()["lock"]["snapshot"]["rectangle"] == RESTORED


def test_refused_verify_does_not_rewrite_geometry():
    """A lock the foreground does not own must not gain a fresh live rect."""
    other = _state(RESTORED, handle=999, pid=4242, process_name="notepad.exe",
                   title="Untitled - Notepad")
    impl = _backend(_state(RESTORED), other)
    impl._window_lock = {
        "backend": "windows_pywinauto",
        "title_re": "^Settings$",
        "process_name": "ApplicationFrameHost.exe",
        "pid": 6028,
        "handle": 196724,
        "strict": True,
        "snapshot": _state(MAXIMIZED),
    }
    out = impl.verify_window_lock(activate=False)
    assert out["ok"] is False
    assert impl.get_window_lock()["lock"]["snapshot"]["rectangle"] == MAXIMIZED
    assert "geometry_refreshed" not in out


def test_history_is_bounded_and_rect_forms_normalized():
    """Win32 `left/top/width/height` rects normalize; history stays bounded."""
    impl = _backend(_state(RESTORED), _state(RESTORED))
    lock = {
        "backend": "windows_pywinauto",
        "process_name": "ApplicationFrameHost.exe",
        "pid": 6028,
        "handle": 196724,
        "strict": False,
        "snapshot": {"ok": True, "rectangle": {"left": -8, "top": -8,
                                               "right": 2558, "bottom": 1321,
                                               "width": 2566, "height": 1329}},
    }
    for i in range(12):
        impl._connected_window_state = lambda i=i: _state(
            {"x": 77 + i, "y": 83, "w": 516, "h": 541})
        impl._window_lock = lock
        impl.verify_window_lock(activate=False)
    assert lock["snapshot"]["rectangle"] == {"x": 88, "y": 83, "w": 516, "h": 541}
    assert len(lock["geometry_history"]) == 8


def test_zero_area_rect_is_not_adopted_as_live_geometry():
    """A minimized/placeholder 0x0 rect must not overwrite real lock geometry."""
    impl = _backend(_state({"x": 0, "y": 0, "w": 0, "h": 0}), _state(RESTORED))
    lock = {
        "backend": "windows_pywinauto",
        "process_name": "ApplicationFrameHost.exe",
        "pid": 6028,
        "handle": 196724,
        "strict": False,
        "snapshot": _state(RESTORED),
    }
    impl._window_lock = lock
    out = impl.verify_window_lock(activate=False)
    assert out["ok"] is True
    assert lock["snapshot"]["rectangle"] == RESTORED
    assert "geometry_refreshed" not in out


def test_historical_evidence_characterizes_the_old_defect():
    """Kept as the record of the live repro (pre-fix behaviour)."""
    lock = _ev("W15b_lock_while_max.json")
    after = _ev("W15c_rect_after_lock.json")
    line = next(l for l in after["stdout"].splitlines() if "h=196724" in l)
    assert "zoomed=False" in line and "W=516 H=541" in line
    assert lock["ok"] is True and lock["verify"]["locked"] is True
    assert lock["lock"]["snapshot"]["rectangle"] == MAXIMIZED
