import pytest

from target.automation.macos_accessibility import MacOSAccessibilityBackend


pytestmark = pytest.mark.unit


def test_connect_with_non_matching_title_does_not_reuse_previous_session(monkeypatch):
    """D36: a title_re that matches nothing must not succeed off the previous session.

    The process_name branch of ``_connect_dispatch`` checks ``is_window_open``
    and, when nothing is found, returns a stale success:

        if self._connected_pid and self._connected_app
           and process_name.lower() in self._connected_app.lower():
            return {"ok": True, "matched": "process_name", "pid": self._connected_pid}

    Live 2026-12-05: after ``connect(Finder, title_re="^ai-projects$")``,
    ``connect(Finder, title_re="^no-such-window-xyz$")`` returned
    ``ok:true/matched:"process_name"`` and the next ``dump_tree`` read the
    still-bound ``ai-projects`` window. The shortcut exists for a product
    adapter that already connected the process, but it cannot tell that case
    apart from a failed lookup and silently widens ``title_re`` to any window
    of the process.
    """
    backend = MacOSAccessibilityBackend()
    backend._connected_pid = 587
    backend._connected_app = "Finder"
    backend._connected_window_snapshot = {
        "pid": 587,
        "title": "ai-projects",
        "owner": "Finder",
        "handle": 654,
    }
    monkeypatch.setattr(backend, "is_window_open", lambda **kw: {
        "ok": True, "found": False, "windows": [], "count": 0,
    })

    result = backend.connect(process_name="Finder", title_re="^no-such-window-xyz$")

    assert result["ok"] is False, (
        "connect(title_re) with zero matching windows returned success off the "
        f"previous session; expected a refusal, got {result!r}"
    )


def test_connect_still_binds_when_the_process_window_matches(monkeypatch):
    """Negative control: a real match in the same process still connects."""
    backend = MacOSAccessibilityBackend()
    window = {
        "app_name": "Finder",
        "window_title": "ai-projects",
        "pid": 587,
        "handle": 654,
        "rectangle": {"x": 340, "y": 312, "w": 980, "h": 562},
    }
    monkeypatch.setattr(backend, "is_window_open", lambda **kw: {
        "ok": True, "found": True, "windows": [window], "count": 1,
    })

    result = backend.connect(process_name="Finder", title_re="^ai-projects$")

    assert result["ok"] is True
    assert result["pid"] == 587
    assert backend._connected_window_snapshot["title"] == "ai-projects"
