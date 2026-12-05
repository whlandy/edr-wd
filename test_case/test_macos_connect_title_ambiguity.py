import pytest

from target.automation.macos_accessibility import MacOSAccessibilityBackend


pytestmark = pytest.mark.unit


def _sibling(handle: int, x: int) -> dict:
    return {
        "app_name": "控制中心",
        "window_title": "Item-0",
        "pid": 583,
        "handle": handle,
        "rectangle": {"x": x, "y": 0, "w": 38, "h": 30},
    }


def test_connect_title_re_refuses_when_several_windows_share_the_title(monkeypatch):
    """D12: the title_re branch must not silently bind the first of N same-title windows.

    Reproduced live 2026-12-05: Control Center (`控制中心`, pid 583) exposes 11
    distinct windows all titled `Item-0` (handles 3678/3667/692/2879/301/142/65/
    56/55/45/46). `connect(title_re="^Item-0$")` returned `ok:true` and bound
    handle 3678 — the first match — with no ambiguity signal, after which
    `lock_window(title_re=...)` bound the same arbitrary sibling. The sibling
    `app_name` branch returns `window_identity_ambiguous` for the same set, so
    the two branches disagree about what is ambiguous.
    """
    backend = MacOSAccessibilityBackend()
    windows = [_sibling(3678, 980), _sibling(3667, 1020), _sibling(692, 1093)]
    monkeypatch.setattr(backend, "is_window_open", lambda **kw: {
        "ok": True, "found": True, "windows": windows,
    })

    result = backend.connect(title_re="^Item-0$")

    assert result["ok"] is False, (
        "connect(title_re) bound the first of three same-title windows; "
        f"expected a refusal, got {result!r}"
    )
    assert result.get("code") == "window_identity_ambiguous"
    assert backend._connected_window_snapshot is None


def test_connect_title_re_still_binds_a_unique_title(monkeypatch):
    """Negative control: a unique title must keep connecting exactly as before."""
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "is_window_open", lambda **kw: {
        "ok": True, "found": True,
        "windows": [{
            "app_name": "Wireshark",
            "window_title": "The Wireshark Network Analyzer",
            "pid": 51914,
            "handle": 3858,
            "rectangle": {"x": 0, "y": 0, "w": 1200, "h": 800},
        }],
    })

    result = backend.connect(title_re="^The Wireshark Network Analyzer$")

    assert result["ok"] is True
    assert result["matched"] == "title_re"
    assert result["pid"] == 51914
