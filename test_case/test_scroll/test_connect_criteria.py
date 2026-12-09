# -*- coding: utf-8 -*-
"""connect() must satisfy every supplied criterion, not just the first.

Two HiSec windows share the title `logo1` (EDRClient.exe and
HiSecEndpointAgent.exe). Dispatching on `title_re` alone and ignoring
`process_name` connects to whichever the enumeration happens to yield first,
and the wrong window then propagates into the window lock and every pointer
action taken through it.
"""

import pytest

import sys as _sys
if "pyautogui" not in _sys.modules:
    _pag = _sys.modules.setdefault("pyautogui", type("pyautogui_stub", (), {})())
    _pag.moveTo = lambda *a, **k: None
    _pag.scroll = lambda *a, **k: None
    _pag.doubleClick = lambda *a, **k: None
    _pag.rightClick = lambda *a, **k: None
    _pag.middleClick = lambda *a, **k: None
    _pag.dragTo = lambda *a, **k: None

from target.automation.windows_pywinauto import WindowsPywinautoBackend

pytestmark = pytest.mark.unit


EDR_CLIENT = {
    "title": "logo1", "process_id": 5948, "handle": 131700,
    "class_name": "Dialog",
}
ENDPOINT_AGENT = {
    "title": "logo1", "process_id": 6960, "handle": 328664,
    "class_name": "Dialog",
}


class _GUI:
    """Records which connect path the backend chose.

    Mirrors the real WindowsGUI filter contract (target/pywinauto_client.py):
    `is_window_open` always passes require_filter=True to
    inspect_native_windows, so an unfiltered query returns
    `window_filter_required`; only `list_windows` enumerates unfiltered.
    An earlier stub "helpfully" answered is_window_open(None, None, None)
    with the full inventory — it loosened the real contract and let the
    pid-only path pass tests while failing against the real client.
    """

    def __init__(self, windows):
        self._windows = windows
        self.calls = []
        self.is_window_open_calls = []

    def list_windows(self):
        # Deliberately NOT recorded in self.calls: those assertions track
        # which connect binding was chosen, not the enumeration source.
        return {"ok": True, "count": len(self._windows),
                "windows": list(self._windows)}

    def is_window_open(self, title_re=None, process_name=None, class_name=None):
        self.is_window_open_calls.append((title_re, process_name, class_name))
        if title_re is None and process_name is None and class_name is None:
            return {"ok": False, "found": False, "count": 0, "windows": [],
                    "code": "window_filter_required",
                    "error": "At least one window filter is required"}
        matched = [
            w for w in self._windows
            if (title_re is None or title_re.strip("^$") in w["title"])
            and (process_name is None or w["process_name"].lower() == process_name.lower())
        ]
        return {"ok": True, "found": bool(matched), "count": len(matched), "windows": matched}

    def connect_by_window(self, handle, pid, timeout=10.0):
        self.calls.append(("window", handle, pid))
        return {"ok": True, "pid": pid, "handle": handle, "title": "logo1"}

    def connect_by_pid(self, pid):
        self.calls.append(("pid", pid))
        return {"ok": True, "pid": pid}

    def connect_by_title(self, title_re, timeout=10.0):
        self.calls.append(("title", title_re))
        return {"ok": True, "title": title_re}

    def connect_by_process(self, process_name, timeout=10.0):
        self.calls.append(("process", process_name))
        return {"ok": True, "process_name": process_name}


class _GUIWithoutWindowConnect(_GUI):
    """An older client that can only bind a whole process."""

    connect_by_window = None


def _backend(windows, gui_class=_GUI):
    impl = WindowsPywinautoBackend.__new__(WindowsPywinautoBackend)
    for w in windows:
        w.setdefault("process_name", "")
    impl._gui = gui_class(windows)
    return impl


def _windows():
    return [
        {**EDR_CLIENT, "process_name": "EDRClient.exe"},
        {**ENDPOINT_AGENT, "process_name": "HiSecEndpointAgent.exe"},
    ]


def test_title_and_process_together_select_the_matching_window():
    impl = _backend(_windows())
    out = impl.connect(title_re="^logo1$", process_name="EDRClient.exe")
    assert out["ok"] is True
    assert out["pid"] == 5948
    assert impl._gui.calls == [("window", 131700, 5948)]


def test_the_same_title_alone_still_uses_the_legacy_single_criterion_path():
    impl = _backend(_windows())
    out = impl.connect(title_re="^logo1$")
    assert out["ok"] is True
    assert impl._gui.calls == [("title", "^logo1$")]


EXPLORER_WINDOWS = [
    {"title": "Desktop", "process_id": 2572, "handle": 328608, "class_name": "Progman",
     "process_name": "explorer.exe"},
    {"title": "Program Manager", "process_id": 2572, "handle": 65870, "class_name": "Progman",
     "process_name": "explorer.exe"},
    {"title": "Taskbar", "process_id": 2572, "handle": 131294, "class_name": "Shell_TrayWnd",
     "process_name": "explorer.exe"},
    {"title": "", "process_id": 2572, "handle": 65946, "class_name": "TrayNotifyWnd",
     "process_name": "explorer.exe"},
    {"title": "", "process_id": 2572, "handle": 983646, "class_name": "Windows.UI.Core.CoreWindow",
     "process_name": "explorer.exe"},
]


def test_pid_only_connect_refuses_when_the_process_owns_several_windows():
    """D14: pid-only connect binds top_window() with no uniqueness check.

    Reproduced live 2026-12-05 on 11.26 (explorer.exe, pid 2572: Desktop,
    Program Manager, Taskbar and two empty-title windows). `connect(pid=2572)`
    returned `{"ok": true, "pid": 2572}` and bound the Taskbar; the following
    `lock_window(pid=2572, strict=false)` recorded handle 131294 title
    'Taskbar'. macOS already refuses the same shape with
    `window_identity_ambiguous` (Wireshark pid 51914, two windows), so the two
    platforms disagree about what is ambiguous.
    """
    impl = _backend([dict(w) for w in EXPLORER_WINDOWS])
    out = impl.connect(pid=2572)

    assert out["ok"] is False, (
        "connect(pid) bound top_window() for a process owning five windows; "
        f"expected a refusal, got {out!r}"
    )
    assert out.get("code") == "window_identity_ambiguous"
    assert {c["handle"] for c in out["candidates"]} == {328608, 65870, 131294, 65946, 983646}
    assert impl._gui.calls == []


def test_pid_only_connect_still_binds_a_single_window_process():
    """Negative control: one window under the pid must keep connecting as before."""
    impl = _backend([dict(EXPLORER_WINDOWS[2])])
    out = impl.connect(pid=2572)

    assert out["ok"] is True
    # Bind the enumerated window exactly; asking top_window() again could
    # switch to a different window created after the uniqueness check.
    assert impl._gui.calls == [("window", EXPLORER_WINDOWS[2]["handle"], 2572)]


def test_pid_only_connect_enumerates_via_list_windows_never_unfiltered_is_window_open():
    """Real filter-contract regression (R11 P1): the real client's
    is_window_open passes require_filter=True, so
    is_window_open(None, None, None) fails with `window_filter_required`
    (native_inventory.py) and a pid-only connect built on it can never
    succeed. The pid-only path must enumerate through list_windows and
    filter by pid itself — a stub that loosens is_window_open back to
    "return everything" must not be what keeps this path alive.
    """
    impl = _backend([dict(EXPLORER_WINDOWS[2])])
    out = impl.connect(pid=2572)

    assert out["ok"] is True
    assert impl._gui.calls == [("window", 131294, 2572)]
    # Not a single unfiltered is_window_open probe: the double records them
    # and this assertion breaks if the backend regresses to the old shape.
    assert impl._gui.is_window_open_calls == []


def test_pid_only_connect_refuses_explicitly_when_enumeration_fails():
    """An unavailable inventory is a structured refusal, never a fallback
    to binding top_window() blind."""
    class _BrokenInventory(_GUI):
        def list_windows(self):
            return {"ok": False, "found": False, "count": 0, "windows": [],
                    "code": "window_inventory_unavailable",
                    "error": "Native window inventory is unavailable"}

    impl = _backend([], gui_class=_BrokenInventory)
    out = impl.connect(pid=2572)

    assert out["ok"] is False
    assert out["code"] == "window_inventory_unavailable"
    assert impl._gui.calls == []


def test_pid_only_connect_refuses_when_the_pid_owns_no_visible_window():
    impl = _backend([{**EDR_CLIENT, "process_name": "EDRClient.exe"}])
    out = impl.connect(pid=2572)

    assert out["ok"] is False
    assert out["code"] == "connect_target_not_found"
    assert out["criteria"] == {"title_re": None, "process_name": None, "pid": 2572}
    assert impl._gui.calls == []


def test_pid_only_connect_without_connect_by_window_binds_the_enumerated_process():
    """Older client without connect_by_window: after the uniqueness check the
    enumerated single-window process may still bind whole-process."""
    impl = _backend([dict(EXPLORER_WINDOWS[2])], gui_class=_GUIWithoutWindowConnect)
    out = impl.connect(pid=2572)

    assert out["ok"] is True
    assert impl._gui.calls == [("pid", 2572)]


def test_a_contradicting_pid_and_process_pair_matches_nothing():
    impl = _backend(_windows())
    out = impl.connect(process_name="EDRClient.exe", pid=6960)
    assert out["ok"] is False
    assert out["code"] == "connect_target_not_found"
    assert impl._gui.calls == []


def test_criteria_matching_several_windows_are_refused_with_candidates():
    duplicates = [
        {**EDR_CLIENT, "process_name": "EDRClient.exe"},
        {**EDR_CLIENT, "process_name": "EDRClient.exe", "handle": 999},
    ]
    impl = _backend(duplicates)
    out = impl.connect(title_re="^logo1$", process_name="EDRClient.exe")
    assert out["ok"] is False
    assert out["code"] == "connect_target_ambiguous"
    assert {c["handle"] for c in out["candidates"]} == {131700, 999}
    assert impl._gui.calls == []


def test_app_name_is_treated_as_a_process_criterion():
    impl = _backend(_windows())
    out = impl.connect(title_re="^logo1$", app_name="EDRClient.exe")
    assert out["ok"] is True and out["pid"] == 5948


def test_a_backend_without_connect_by_window_falls_back_to_pid():
    impl = _backend(_windows(), gui_class=_GUIWithoutWindowConnect)
    out = impl.connect(title_re="^logo1$", process_name="EDRClient.exe")
    assert out["ok"] is True
    assert impl._gui.calls == [("pid", 5948)]


def test_no_criteria_is_still_an_explicit_error():
    impl = _backend(_windows())
    out = impl.connect()
    assert out["ok"] is False and "Must specify" in out["error"]
