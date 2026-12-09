import pytest

from target.automation.macos_accessibility import _MacOSConnectedApp


pytestmark = pytest.mark.unit


class _FakeBackend:
    """Minimal backend surface consumed by ``_MacOSConnectedApp``."""

    def __init__(self, windows, pid):
        self._windows = windows
        self._connected_pid = pid

    def list_windows(self):
        return {"ok": True, "windows": self._windows}

    def _list_windows_cg(self):  # pragma: no cover - fallback path only
        return self._windows


def test_connected_app_windows_are_enumeration_order_not_connection():
    """D54: ``restore_edr`` takes ``windows()[0]`` of the pid, not the connected window.

    Live 2026-12-05 (macOS, HiSecEndpoint pid 36362, three same-pid windows):

        connect(handle=3489 "华为HiSec Endpoint", rect 379,179,922x602)
        restore_edr() -> rectangle {520,271,880x603}   # 日志中心, handle 3515

    ``target/server.py:1905`` does ``win = wins[0]`` with no handle check, and
    ``_MacOSConnectedApp.windows()`` returns every same-pid window in CG
    enumeration order. Connecting the *other* window (3515) returned 520,271
    three times, i.e. the selection follows enumeration order, not the
    connection or the window lock.

    A guard: given a connected handle whose window is NOT first, the proxy list
    must be ordered/deduplicated so a caller using [0] cannot silently pick a
    sibling. This test pins the observed behaviour and fails once fixed.
    """
    backend = _FakeBackend([
        {"handle": 3515, "pid": 36362, "title": "日志中心",
         "rectangle": {"x": 520, "y": 271, "w": 880, "h": 603}},
        {"handle": 3489, "pid": 36362, "title": "华为HiSec Endpoint",
         "rectangle": {"x": 379, "y": 179, "w": 922, "h": 602}},
    ], pid=36362)
    backend._connected_window_snapshot = {
        "pid": 36362,
        "title": "华为HiSec Endpoint",
        "owner": "HiSecEndpoint",
        "handle": 3489,
        "rectangle": {"x": 379, "y": 179, "w": 922, "h": 602},
    }

    windows = _MacOSConnectedApp(backend).windows()
    first = windows[0].rectangle

    assert (first.left, first.top) == (379, 179), (
        "restore_edr uses windows()[0]; it must be the connected window "
        f"(handle 3489), got {first.left},{first.top}"
    )


def test_connected_app_windows_skip_rows_without_rectangle():
    """D54 second form: a ghost row (D20) first makes ``restore_edr`` raise.

    Live 2026-12-05 (Google Chrome pid 28342): ``list_windows`` puts the
    ``handle:null`` ghost row first; ``restore_edr`` selected it and returned
    ``window_rectangle_unavailable`` even though the connected handle 267 had a
    valid 1680x961 rectangle. Windows without geometry must not be candidates.
    """
    backend = _FakeBackend([
        {"handle": None, "pid": 28342, "title": "Branches - Google Chrome",
         "rectangle": None},
        {"handle": 267, "pid": 28342, "title": "Branches",
         "rectangle": {"x": 0, "y": 30, "w": 1680, "h": 961}},
    ], pid=28342)
    backend._connected_window_snapshot = {
        "pid": 28342,
        "title": "Branches",
        "owner": "Google Chrome",
        "handle": 267,
        "rectangle": {"x": 0, "y": 30, "w": 1680, "h": 961},
    }

    windows = _MacOSConnectedApp(backend).windows()

    assert windows, "connected app returned no windows"
    rect = windows[0].rectangle
    assert (rect.left, rect.top, rect.width(), rect.height()) == (0, 30, 1680, 961)
