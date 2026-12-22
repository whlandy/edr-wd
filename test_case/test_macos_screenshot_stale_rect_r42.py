"""Observe a moved Retina window through the production capture and lock paths."""
from target.automation import macos_accessibility as mac

OLD = {"x": 300, "y": 418, "w": 520, "h": 332}
LIVE = {"x": 200, "y": 290, "w": 800, "h": 560}


def _connected():
    backend = mac.MacOSAccessibilityBackend()
    window = {"pid": 42, "handle": 4168, "rectangle": OLD}
    backend._connected_window_snapshot = dict(window, rectangle_verified=True)
    backend._window_lock = {"pid": 42, "handle": 4168, "snapshot": dict(window)}
    backend._list_windows_cg = lambda: [window]
    backend._frontmost_window_state = lambda: dict(window, ok=True)
    return backend, window


def test_screenshot_after_resize_does_not_reuse_stale_rectangle(monkeypatch):
    backend, window = _connected()
    monkeypatch.setattr(mac, "capture_png", lambda r: (b"png", 2*r[2], 2*r[3]))
    before = backend.screenshot()
    assert before["origin"] == [300, 418] and before["width"] == 1040
    window["rectangle"] = LIVE
    after = backend.screenshot()
    assert after["ok"] and after["capture_scope"] == "window"
    assert (after["origin"], after["width"], after["height"]) == ([200, 290], 1600, 1120)


def test_verify_window_lock_flags_rectangle_drift():
    backend, window = _connected()
    assert backend._window_lock["snapshot"]["rectangle"] == OLD
    window["rectangle"] = LIVE
    verify = backend.verify_window_lock(activate=False)
    assert verify["ok"] and verify["locked"]
    assert verify["lock"]["snapshot"]["rectangle"] == LIVE


def test_refresh_rect_short_circuit_ignores_live_move():
    """Root cause: the verified-rect short-circuit never re-reads geometry."""
    pytest = __import__("pytest")
    from target.automation.macos_accessibility import MacOSAccessibilityBackend

    backend = MacOSAccessibilityBackend()

    class _MovedWindows:
        def __init__(self):
            self.calls = 0

        def __call__(self):
            self.calls += 1
            return [{
                "handle": 4168,
                "pid": 5516,
                "app_name": "explore_probe_r42",
                "window_title": "EDR-GA-PROBE-R42",
                "rectangle": {"x": 200, "y": 290, "w": 800, "h": 560},
            }]

    moved = _MovedWindows()
    backend._list_windows_cg = moved  # type: ignore[attr-defined]
    backend._connected_window_snapshot = {
        "pid": 5516,
        "handle": 4168,
        "owner": "explore_probe_r42",
        "title": "EDR-GA-PROBE-R42",
        "rectangle": {"x": 300, "y": 418, "w": 520, "h": 332},
        "rectangle_verified": True,  # set at lock time, before the move
    }

    refreshed = backend._refresh_connected_window_rectangle()
    snapshot = backend._connected_window_snapshot["rectangle"]

    assert refreshed is False or snapshot == {"x": 200, "y": 290, "w": 800, "h": 560}, (
        "refresh trusted the old 'verified' rectangle and never consulted the "
        f"live window list (liveness probe calls={moved.calls}); "
        f"snapshot stayed {snapshot}")


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
