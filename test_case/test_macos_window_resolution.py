import pytest

from target.automation import macos_accessibility
from target.automation.macos_accessibility import MacOSAccessibilityBackend


pytestmark = pytest.mark.unit


def test_is_window_open_prefers_exact_process_over_agent_substring(monkeypatch):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "list_windows", lambda: {
        "ok": True,
        "windows": [
            {"app_name": "HiSecEndpointAgent", "window_title": "Agent", "pid": 906},
            {"app_name": "HiSecEndpoint", "window_title": "HiSec Endpoint", "pid": 89316},
        ],
    })

    result = backend.is_window_open(process_name="HiSecEndpoint")

    assert result["found"] is True
    assert result["windows"][0]["pid"] == 89316


def test_connect_applies_title_when_process_name_is_present(monkeypatch):
    backend = MacOSAccessibilityBackend()
    observed = {}

    def find_window(**kwargs):
        observed.update(kwargs)
        return {
            "ok": True,
            "found": True,
            "windows": [{
                "app_name": "HiSecEndpoint",
                "window_title": "HiSec Endpoint",
                "pid": 89316,
                "rectangle": {"x": 10, "y": 20, "w": 920, "h": 600},
            }],
        }

    monkeypatch.setattr(backend, "is_window_open", find_window)

    result = backend.connect(
        process_name="HiSecEndpoint",
        title_re="^HiSec Endpoint$",
    )

    assert result == {"ok": True, "matched": "process_name", "pid": 89316}
    assert observed == {
        "process_name": "HiSecEndpoint",
        "title_re": "^HiSec Endpoint$",
    }
    assert backend._connected_window_snapshot["title"] == "HiSec Endpoint"


def test_cached_process_window_does_not_bypass_title_filter(monkeypatch):
    backend = MacOSAccessibilityBackend()

    class Window:
        _win_info = {"title": "HiSec Endpoint", "pid": 89316}

        def rectangle(self):
            raise RuntimeError("no AX rectangle")

    class ConnectedApp:
        def windows(self):
            return [Window()]

    backend._connected_app = "HiSecEndpoint"
    backend._connected_app_instance = ConnectedApp()
    monkeypatch.setattr(backend, "list_windows", lambda: {
        "ok": True,
        "windows": [{
            "app_name": "HiSecEndpoint",
            "window_title": "日志中心",
            "pid": 89316,
        }],
    })

    result = backend.is_window_open(
        process_name="HiSecEndpoint",
        title_re="^日志中心$",
    )

    assert result["found"] is True
    assert result["windows"][0]["window_title"] == "日志中心"


def test_explicit_title_does_not_use_hisec_fallback(monkeypatch):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "list_windows", lambda: {
        "ok": True,
        "windows": [{
            "app_name": "HiSecEndpoint",
            "window_title": "HiSec Endpoint",
            "pid": 89316,
        }],
    })

    result = backend.is_window_open(
        process_name="HiSecEndpoint",
        title_re="^日志中心$",
    )

    assert result == {"ok": True, "found": False, "windows": [], "count": 0}


def test_activate_app_uses_exact_window_owner_pid(monkeypatch):
    backend = MacOSAccessibilityBackend()
    scripts = []
    monkeypatch.setattr(backend, "list_windows", lambda: {
        "ok": True,
        "windows": [
            {"app_name": "HiSecEndpointAgent", "pid": 906},
            {"app_name": "HiSecEndpoint", "pid": 89316, "handle": 302,
             "rectangle": {"x": 0, "y": 0, "w": 640, "h": 480}},
        ],
    })
    monkeypatch.setattr(backend, "_frontmost_window_state", lambda: {
        "ok": True,
        "process_name": "EDRClient",
        "pid": 89316,
        "title": "HiSec Endpoint",
    })

    def run_osascript(script, timeout=10):
        scripts.append(script)
        if script.startswith("tell application \"") and "System Events" not in script:
            return 1, "application alias not found"
        return 0, ""

    monkeypatch.setattr(macos_accessibility, "_run_osascript", run_osascript)

    result = backend.activate_app(app_name="HiSecEndpoint")

    assert result["ok"] is True
    assert result["pid"] == 89316
    assert result["method"] == "pid"
    assert any("unix id is 89316" in script for script in scripts)


def test_activate_app_does_not_report_success_for_windowless_process(monkeypatch):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "_pid_for_bundle", lambda _bundle: 66251)
    monkeypatch.setattr(backend, "list_windows", lambda: {"ok": True, "windows": []})
    monkeypatch.setattr(backend, "_frontmost_window_state", lambda: {
        "ok": True, "process_name": "ChatGPT", "pid": 40329, "title": "",
    })
    monkeypatch.setattr(macos_accessibility, "_run_osascript", lambda _script, timeout=10: (0, ""))

    result = backend.activate_app(bundle_id="com.apple.calculator", window_timeout=0)

    assert result["ok"] is False
    assert result["code"] == "product_window_missing"
    assert result["pid"] == 66251


def test_connect_by_pid_keeps_observed_title_and_native_window(monkeypatch):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "list_windows", lambda: {"ok": True, "windows": [{
        "app_name": "计算器", "pid": 42, "window_title": "计算器",
        "handle": 12719, "rectangle": {"x": 315, "y": 426, "w": 207, "h": 368},
    }]})
    result = backend.connect(pid=42, process_name="Calculator", title_re="^计算器$")
    assert result["ok"] is True
    assert backend._connected_window_snapshot == {
        "pid": 42, "title": "计算器", "owner": "Calculator",
        "handle": 12719, "rectangle": {"x": 315, "y": 426, "w": 207, "h": 368},
    }


@pytest.mark.parametrize("selector", ["bundle_id", "app_name"])
def test_connect_after_activation_uses_real_window_not_fabricated_bounds(
        monkeypatch, selector):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "activate_app", lambda **_kwargs: {"ok": True, "pid": 42})
    monkeypatch.setattr(backend, "list_windows", lambda: {"ok": True, "windows": [{
        "app_name": "计算器", "pid": 42, "window_title": "计算器",
        "handle": 12719, "rectangle": {"x": 315, "y": 426, "w": 207, "h": 368},
    }]})
    result = backend.connect(**{selector: (
        "com.apple.calculator" if selector == "bundle_id" else "Calculator")})
    assert result == {"ok": True, "matched": selector, "pid": 42}
    assert backend._connected_window_snapshot["rectangle"] == {
        "x": 315, "y": 426, "w": 207, "h": 368}
    assert backend._connected_window_snapshot["handle"] == 12719


def test_connect_after_activation_rejects_missing_window(monkeypatch):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "activate_app", lambda **_kwargs: {"ok": True, "pid": 42})
    monkeypatch.setattr(backend, "list_windows", lambda: {"ok": True, "windows": []})
    assert backend.connect(bundle_id="com.apple.calculator")["code"] == \
        "window_identity_unavailable"


def test_connected_window_cache_uses_live_bounds_and_does_not_resurrect_closed_window(
        monkeypatch):
    backend = MacOSAccessibilityBackend()
    visible = [{"app_name": "Calculator", "pid": 42,
                "window_title": "Calculator", "handle": 99,
                "rectangle": {"x": 10, "y": 20, "w": 207, "h": 368}}]
    monkeypatch.setattr(backend, "list_windows",
                        lambda: {"ok": True, "windows": visible})
    assert backend.connect(pid=42, process_name="Calculator")["ok"] is True
    opened = backend.is_window_open(process_name="Calculator")
    assert opened["windows"][0]["rectangle"] == {
        "x": 10, "y": 20, "w": 207, "h": 368}
    visible.clear()
    assert backend.is_window_open(process_name="Calculator")["found"] is False


def test_connect_by_pid_refuses_missing_or_duplicate_windows(monkeypatch):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "list_windows", lambda: {"ok": True, "windows": []})
    assert backend.connect(pid=42)["code"] == "window_identity_unavailable"
    monkeypatch.setattr(backend, "list_windows", lambda: {"ok": True, "windows": [
        {"pid": 42, "window_title": "计算器"},
        {"pid": 42, "window_title": "计算器"},
    ]})
    assert backend.connect(pid=42, title_re="^计算器$")["code"] == "window_identity_ambiguous"


def test_connect_by_native_identity_selects_same_title_sibling(monkeypatch):
    backend = MacOSAccessibilityBackend()
    windows = [
        {"pid": 42, "handle": handle, "window_title": "日志中心",
         "app_name": "EDRClient", "rectangle": {"x": x, "y": 0, "w": 100, "h": 100}}
        for handle, x in ((101, 0), (202, 300))
    ]
    monkeypatch.setattr(backend, "list_windows", lambda: {"ok": True, "windows": windows})

    assert backend.connect_window_identity(202, 42)["ok"] is True
    assert backend._connected_window_snapshot["handle"] == 202
    assert backend._connected_window_snapshot["rectangle"]["x"] == 300
    assert backend.connect_window_identity(202, 43)["code"] == "window_identity_unavailable"
    windows.append(dict(windows[1]))
    assert backend.connect_window_identity(202, 42)["code"] == "window_identity_ambiguous"


def test_window_lock_uses_pid_as_canonical_process_identity():
    backend = MacOSAccessibilityBackend()

    assert backend._state_matches_lock(
        {
            "ok": True,
            "process_name": "EDRClient",
            "pid": 89316, "handle": 302,
            "title": "HiSec Endpoint",
        },
        {
            "process_name": "HiSecEndpoint",
            "pid": 89316, "handle": 302,
            "title_re": "^HiSec Endpoint$",
        },
    )


def test_native_window_lock_rejects_same_title_sibling():
    backend = MacOSAccessibilityBackend()
    lock = {"pid": 42, "title_re": "^日志中心$", "handle": 202}
    state = {"ok": True, "pid": 42, "title": "日志中心", "handle": 101}
    assert backend._state_matches_lock(state, lock) is False
    assert backend._state_matches_lock({**state, "handle": 202}, lock) is True
    assert backend._state_matches_lock({k: v for k, v in state.items() if k != "handle"}, lock) is False


def test_frontmost_resolves_native_identity_from_cg_zorder(monkeypatch):
    backend = MacOSAccessibilityBackend()
    backend._window_lock = {"pid": 42, "title_re": "^日志中心$", "handle": 202,
                            "process_name": "EDRClient"}
    monkeypatch.setattr(macos_accessibility, "_run_osascript",
                        lambda _script, timeout=5: (0, "EDRClient\t42\t日志中心"))
    monkeypatch.setattr(backend, "_cg_window_zorder", lambda: [
        {"pid": 42, "title": "日志中心", "number": 101,
         "rect": (0.0, 0.0, 100.0, 100.0)},
        {"pid": 42, "title": "日志中心", "number": 202,
         "rect": (0.0, 0.0, 100.0, 100.0)},
    ])
    monkeypatch.setattr(backend, "_locked_window_visible_state", lambda _lock: None)
    assert backend._frontmost_window_state()["handle"] == 101
    assert backend.verify_window_lock(activate=False)["ok"] is False


def test_frontmost_exact_lock_uses_cg_title_when_system_events_title_is_empty(monkeypatch):
    backend = MacOSAccessibilityBackend()
    backend._window_lock = {"pid": 42, "title_re": "^日志中心$", "handle": 202,
                            "process_name": "EDRClient"}
    monkeypatch.setattr(macos_accessibility, "_run_osascript",
                        lambda _script, timeout=5: (0, "EDRClient\t42\t"))
    monkeypatch.setattr(backend, "_cg_window_zorder", lambda: [
        {"pid": 42, "title": "日志中心", "number": 202,
         "rect": (0.0, 0.0, 100.0, 100.0)},
    ])
    assert backend.verify_window_lock(activate=False)["ok"] is True


def test_recording_screenshot_rectangle_must_come_from_matching_cg_window(monkeypatch):
    backend = MacOSAccessibilityBackend()
    backend._connected_pid = 89316
    backend._connected_app = "EDRClient"
    backend._connected_window_snapshot = {
        "pid": 89316,
        "owner": "HiSecEndpoint",
        "title": "华为HiSec Endpoint",
        "rectangle": {"x": 0, "y": 0, "w": 800, "h": 600},
    }
    monkeypatch.setattr(backend, "_list_windows_cg", lambda: [
        {
            "app_name": "Other", "window_title": "Other", "pid": 10,
            "rectangle": {"x": 1, "y": 2, "w": 1200, "h": 800},
        },
        {
            "app_name": "HiSecEndpoint", "window_title": "华为HiSec Endpoint",
            "pid": 89316,
            "rectangle": {"x": 120, "y": 80, "w": 920, "h": 600},
        },
    ])

    assert backend._refresh_connected_window_rectangle() is True
    assert backend._connected_window_snapshot["rectangle"] == {
        "x": 120, "y": 80, "w": 920, "h": 600,
    }
    assert backend._connected_window_snapshot["rectangle_verified"] is True


def test_recording_screenshot_rectangle_fails_closed_without_matching_window(monkeypatch):
    backend = MacOSAccessibilityBackend()
    backend._connected_pid = 89316
    backend._connected_window_snapshot = {
        "pid": 89316,
        "owner": "HiSecEndpoint",
        "title": "华为HiSec Endpoint",
        "rectangle": {"x": 0, "y": 0, "w": 800, "h": 600},
    }
    monkeypatch.setattr(backend, "_list_windows_cg", lambda: [])

    assert backend._refresh_connected_window_rectangle() is False
    assert backend._connected_window_snapshot.get("rectangle_verified") is not True


def test_recording_screenshot_rectangle_uses_exact_native_identity(monkeypatch):
    backend = MacOSAccessibilityBackend()
    backend._connected_pid = 42
    backend._connected_window_snapshot = {"pid": 42, "title": "日志中心",
                                          "owner": "EDRClient", "handle": 202}
    monkeypatch.setattr(backend, "_list_windows_cg", lambda: [
        {"pid": 42, "handle": handle, "window_title": "日志中心",
         "rectangle": {"x": x, "y": 0, "w": 100, "h": 100}}
        for handle, x in ((101, 0), (202, 300))
    ])
    assert backend._refresh_connected_window_rectangle() is True
    assert backend._connected_window_snapshot["rectangle"]["x"] == 300


def test_ax_tree_and_control_lookup_are_scoped_to_connected_native_window(monkeypatch):
    backend = MacOSAccessibilityBackend()
    backend._connected_pid = 42
    backend._connected_app = "EDRClient"
    backend._connected_window_snapshot = {
        "pid": 42, "handle": 202, "title": "日志中心", "rectangle_verified": True,
        "rectangle": {"x": 300, "y": 0, "w": 100, "h": 100},
    }
    controls = [
        {"depth": 0, "path": "w1", "window_title": "日志中心",
         "rectangle": {"x": 0, "y": 0, "w": 100, "h": 100}},
        {"depth": 1, "path": "w1.1", "window_title": "日志中心",
         "automation_id": "wrongWindow", "rectangle": {"x": 10, "y": 10, "w": 20, "h": 20}},
        {"depth": 0, "path": "w2", "window_title": "日志中心",
         "rectangle": {"x": 302, "y": 1, "w": 98, "h": 99}},
        {"depth": 1, "path": "w2.1", "window_title": "日志中心",
         "automation_id": "rightWindow", "rectangle": {"x": 310, "y": 10, "w": 20, "h": 20}},
    ]
    monkeypatch.setattr(macos_accessibility, "_run_osascript",
                        lambda _script, timeout=20: (0, "tree"))
    monkeypatch.setattr(backend, "_list_windows_cg", lambda: [
        {"pid": 42, "handle": 202, "window_title": "日志中心",
         "rectangle": {"x": 300, "y": 0, "w": 100, "h": 100}}])
    monkeypatch.setattr(backend, "_parse_ax_tree_lines", lambda _out: controls)

    tree = backend.dump_tree(max_depth=2)
    assert tree["ok"] is True
    assert [item["path"] for item in tree["controls"]] == ["w2", "w2.1"]
    assert backend._find_ax_control(automation_id="wrongWindow")[1] is None
    assert backend._find_ax_control(automation_id="rightWindow")[1]["path"] == "w2.1"


def test_ax_tree_refuses_ambiguous_same_geometry_window_roots(monkeypatch):
    backend = MacOSAccessibilityBackend()
    backend._connected_app = "EDRClient"
    backend._connected_window_snapshot = {
        "pid": 42, "handle": 202, "rectangle_verified": True,
        "rectangle": {"x": 300, "y": 0, "w": 100, "h": 100},
    }
    controls = [
        {"depth": 0, "path": path,
         "rectangle": {"x": 300, "y": 0, "w": 100, "h": 100}}
        for path in ("w1", "w2")
    ]
    monkeypatch.setattr(macos_accessibility, "_run_osascript",
                        lambda _script, timeout=20: (0, "tree"))
    monkeypatch.setattr(backend, "_list_windows_cg", lambda: [
        {"pid": 42, "handle": 202, "window_title": "日志中心",
         "rectangle": {"x": 300, "y": 0, "w": 100, "h": 100}}])
    monkeypatch.setattr(backend, "_parse_ax_tree_lines", lambda _out: controls)
    assert backend.dump_tree()["code"] == "window_control_scope_ambiguous"


def test_list_windows_enriches_system_events_window_with_cg_rectangle(monkeypatch):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(
        macos_accessibility,
        "_run_osascript",
        lambda _script, timeout=15: (
            0, "Python\t321\tedr-gui-automation Recorder [recorder_ui=true]\n",
        ),
    )
    monkeypatch.setattr(backend, "_list_windows_cg", lambda: [{
        "app_name": "Python",
        "window_title": "edr-gui-automation Recorder [recorder_ui=true]",
        "pid": 321,
        "rectangle": {"x": 400, "y": 100, "w": 300, "h": 120},
        "source": "cgwindowlist",
    }])

    result = backend.list_windows()

    assert result["count"] == 1
    assert result["windows"][0]["rectangle"] == {
        "x": 400, "y": 100, "w": 300, "h": 120,
    }
    assert result["windows"][0]["source"] == "system_events+cgwindowlist"


def test_list_windows_preserves_distinct_cg_ids_for_same_pid_and_title(monkeypatch):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(
        macos_accessibility, "_run_osascript",
        lambda _script, timeout=15: (0, "EDRClient\t321\t日志中心\nEDRClient\t321\t日志中心\n"),
    )
    monkeypatch.setattr(backend, "_list_windows_cg", lambda: [
        {"app_name": "EDRClient", "window_title": "日志中心", "pid": 321,
         "handle": 101, "rectangle": {"x": 100, "y": 100, "w": 300, "h": 200},
         "source": "cgwindowlist"},
        {"app_name": "EDRClient", "window_title": "日志中心", "pid": 321,
         "handle": 202, "rectangle": {"x": 500, "y": 100, "w": 300, "h": 200},
         "source": "cgwindowlist"},
    ])

    result = backend.list_windows()

    assert result["count"] == 2
    assert {item.get("handle") for item in result["windows"]} == {101, 202}
    assert {item["rectangle"]["x"] for item in result["windows"]} == {100, 500}


def test_list_windows_does_not_guess_id_when_same_title_inventory_counts_disagree(monkeypatch):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(
        macos_accessibility, "_run_osascript",
        lambda _script, timeout=15: (0, "EDRClient\t321\t日志中心\nEDRClient\t321\t日志中心\n"),
    )
    monkeypatch.setattr(backend, "_list_windows_cg", lambda: [{
        "app_name": "EDRClient", "window_title": "日志中心", "pid": 321,
        "handle": 101, "rectangle": {"x": 100, "y": 100, "w": 300, "h": 200},
        "source": "cgwindowlist",
    }])

    result = backend.list_windows()

    assert result["count"] == 3
    assert sum(item.get("handle") == 101 for item in result["windows"]) == 1
    assert sum(item.get("handle") is None for item in result["windows"]) == 2


def test_list_windows_retains_unmatched_system_window_when_cg_finds_fewer(monkeypatch):
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(
        macos_accessibility, "_run_osascript",
        lambda _script, timeout=15: (
            0, "EDRClient\t321\t日志中心\n" * 3,
        ),
    )
    monkeypatch.setattr(backend, "_list_windows_cg", lambda: [
        {"app_name": "EDRClient", "window_title": "日志中心", "pid": 321,
         "handle": handle, "rectangle": {"x": x, "y": 100, "w": 300, "h": 200},
         "source": "cgwindowlist"}
        for handle, x in ((101, 100), (202, 500))
    ])

    result = backend.list_windows()

    assert result["count"] == 5
    assert sum(item.get("handle") is None for item in result["windows"]) == 3


def _lock(pid=1981, process="HiSecEndpointAgent", title="华为智能终端安全系统"):
    return {
        "backend": "macos_accessibility",
        "process_name": process,
        "pid": pid,
        "title_re": title,
        "snapshot": {"process_name": process, "pid": pid, "title": title},
    }


def _zorder_window(pid, title, rect):
    return {"pid": pid, "title": title, "number": pid, "rect": rect}


def test_a_background_only_window_lock_verifies_by_z_order(monkeypatch):
    """A tray-style agent never becomes System Events' frontmost process.

    HiSec's agent and client are both background-only, so the frontmost-process
    check can never succeed for them no matter how visible the window is.
    Without a fallback, a lock on the real product's own window was
    unverifiable and every recording of it refused to start.
    """
    backend = MacOSAccessibilityBackend()
    backend._window_lock = _lock()
    monkeypatch.setattr(backend, "_is_background_only", lambda name: True)
    monkeypatch.setattr(backend, "_desktop_chrome_pids", lambda: set())
    monkeypatch.setattr(backend, "_cg_window_zorder", lambda: [
        _zorder_window(1981, "华为智能终端安全系统", (0.0, 99.0, 920.0, 610.0)),
        _zorder_window(4242, "Some Editor", (0.0, 800.0, 500.0, 200.0)),
    ])

    state = backend._locked_window_visible_state(backend._window_lock)

    assert state is not None
    assert state["process_name"] == "HiSecEndpointAgent"
    assert state["matched_by"] == "cg_zorder_unoccluded"


def test_background_only_exact_lock_rejects_overlapping_same_app_sibling(monkeypatch):
    backend = MacOSAccessibilityBackend()
    lock = {**_lock(pid=42, process="EDRClient", title="日志中心"), "handle": 202}
    monkeypatch.setattr(backend, "_is_background_only", lambda _name: True)
    monkeypatch.setattr(backend, "_desktop_chrome_pids", lambda: set())
    monkeypatch.setattr(backend, "_cg_window_zorder", lambda: [
        {"pid": 42, "title": "日志中心", "number": 101,
         "rect": (0.0, 0.0, 100.0, 100.0)},
        {"pid": 42, "title": "日志中心", "number": 202,
         "rect": (0.0, 0.0, 100.0, 100.0)},
    ])
    assert backend._locked_window_visible_state(lock) is None


def test_a_genuinely_covered_background_window_is_not_treated_as_locked(monkeypatch):
    backend = MacOSAccessibilityBackend()
    backend._window_lock = _lock()
    monkeypatch.setattr(backend, "_is_background_only", lambda name: True)
    monkeypatch.setattr(backend, "_desktop_chrome_pids", lambda: set())
    monkeypatch.setattr(backend, "_cg_window_zorder", lambda: [
        _zorder_window(4242, "Another App", (0.0, 0.0, 1920.0, 1080.0)),
        _zorder_window(1981, "华为智能终端安全系统", (0.0, 99.0, 920.0, 610.0)),
    ])

    assert backend._locked_window_visible_state(backend._window_lock) is None


def test_the_docks_desktop_spanning_entry_does_not_count_as_occlusion(monkeypatch):
    """Dock registers a full-screen CGWindowList entry it does not paint.

    Discovered live: it made a fully visible HiSec window read as covered,
    so the z-order fallback rejected a lock that was in fact perfectly valid.
    """
    backend = MacOSAccessibilityBackend()
    backend._window_lock = _lock()
    monkeypatch.setattr(backend, "_is_background_only", lambda name: True)
    monkeypatch.setattr(backend, "_desktop_chrome_pids", lambda: {1631})
    monkeypatch.setattr(backend, "_cg_window_zorder", lambda: [
        _zorder_window(1631, "Dock", (0.0, 0.0, 1920.0, 1080.0)),
        _zorder_window(1981, "华为智能终端安全系统", (0.0, 99.0, 920.0, 610.0)),
    ])

    state = backend._locked_window_visible_state(backend._window_lock)

    assert state is not None
    assert state["matched_by"] == "cg_zorder_unoccluded"


def test_a_regular_application_does_not_use_the_z_order_fallback(monkeypatch):
    """The fallback exists for processes that cannot be frontmost at all.

    A normal app that simply is not in front right now must still fail the
    lock check, or the lock would stop meaning anything.
    """
    backend = MacOSAccessibilityBackend()
    backend._window_lock = _lock(pid=36245, process="TextEdit", title="notes.txt")
    monkeypatch.setattr(backend, "_is_background_only", lambda name: False)

    assert backend._locked_window_visible_state(backend._window_lock) is None


def test_a_background_window_that_is_not_on_screen_is_never_matched(monkeypatch):
    backend = MacOSAccessibilityBackend()
    backend._window_lock = _lock()
    monkeypatch.setattr(backend, "_is_background_only", lambda name: True)
    monkeypatch.setattr(backend, "_desktop_chrome_pids", lambda: set())
    monkeypatch.setattr(backend, "_cg_window_zorder", lambda: [])

    assert backend._locked_window_visible_state(backend._window_lock) is None


def test_a_window_is_matched_by_its_executable_not_the_application_name(monkeypatch):
    """The application name is not always the process that owns the window.

    HiSec's client windows report an owner of "HiSecEndpoint" while the
    process is "EDRClient". Matching on that name alone found nothing, so
    connect fell through to the activation path and attached to a root
    daemon with no UI — every accessibility query then went to the wrong
    process, which looked like the client refusing to be enumerated at all.
    """
    backend = MacOSAccessibilityBackend()
    monkeypatch.setattr(backend, "list_windows", lambda: {
        "ok": True,
        "windows": [
            {"app_name": "HiSecEndpoint", "window_title": "HiSec Endpoint",
             "pid": 41916, "process_id": 41916},
        ],
    })
    monkeypatch.setattr(
        MacOSAccessibilityBackend, "_window_owned_by_process",
        staticmethod(lambda window, process_lc: int(window.get("pid")) == 41916
                     and process_lc == "edrclient"),
    )

    result = backend.is_window_open(process_name="EDRClient", title_re=".*")

    assert result["found"] is True
    assert result["windows"][0]["pid"] == 41916


def test_window_ownership_falls_back_to_the_application_name():
    """A pid that cannot be resolved must not make the window unmatchable."""
    owned = MacOSAccessibilityBackend._window_owned_by_process

    assert owned({"app_name": "HiSecEndpoint", "pid": None}, "hisecendpoint") is True
    assert owned({"app_name": "HiSecEndpoint", "pid": None}, "notepad") is False
