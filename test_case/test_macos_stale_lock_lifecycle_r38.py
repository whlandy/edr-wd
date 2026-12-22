"""Capture and reconnect after a process exits."""
from target.automation.macos_accessibility import MacOSAccessibilityBackend


def _dead_backend():
    backend = MacOSAccessibilityBackend()
    backend._connected_app = "Probe"
    backend._connected_pid = 343
    backend._connected_window_snapshot = {
        "pid": 343, "handle": 42, "rectangle_verified": True,
        "rectangle": {"x": 640, "y": 358, "w": 480, "h": 332}}
    backend._list_windows_cg = lambda: []
    backend.list_windows = lambda: {"ok": True, "windows": []}
    return backend


def test_screenshot_after_owning_process_exit_is_not_a_window_capture():
    result = _dead_backend().screenshot()
    assert result["ok"] is False and "image_b64" not in result


def test_refresh_does_not_trust_a_previously_verified_rectangle():
    """D73 root cause: rectangle_verified short-circuit skips the liveness re-read."""
    from target.automation.macos_accessibility import MacOSAccessibilityBackend

    backend = MacOSAccessibilityBackend()

    class _DeadWindows:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self):
            self.calls += 1
            return []  # the owning process is gone: no live window matches

    dead = _DeadWindows()
    backend._list_windows_cg = dead  # type: ignore[attr-defined]
    backend._connected_window_snapshot = {
        "pid": 343,
        "handle": 4131,
        "title": "EDR-GA-PROBE-R38",
        "rectangle": {"x": 640, "y": 358, "w": 480, "h": 332},
        "rectangle_verified": True,  # set when the window was alive
    }

    refreshed = backend._refresh_connected_window_rectangle()

    # A stale-but-"verified" rectangle must not be treated as still valid.
    assert refreshed is False, (
        "rectangle stayed 'verified' after the window vanished; "
        f"liveness probe was called {dead.calls} times")


def test_connect_by_process_name_after_exit_does_not_return_stale_pid():
    backend = _dead_backend()
    assert not backend.is_window_open(process_name="Probe")["found"]
    assert not backend.connect(process_name="Probe")["ok"]


def test_duplicate_connect_requires_a_real_window():
    backend = _dead_backend()
    for _ in range(2):
        assert not backend.connect(process_name="Probe")["ok"]
    backend.list_windows = lambda: {"ok": True, "windows": [
        {"pid": 344, "handle": 43, "app_name": "Probe", "window_title": "New"}]}
    assert backend.connect(process_name="Probe")["pid"] == 344
