"""Join native top-level HWNDs to UIA without using UIA ancestry as HWND ancestry.

Qt may expose one native popup as a child of another popup in the UIA tree.
Desktop(UIA).windows()/is_top_level() then omit a live, visible HWND. Native
enumeration is authoritative for membership; UIA only enriches each exact HWND.
"""
from __future__ import annotations

import ctypes
import math
import re
import time
from ctypes import wintypes
from functools import lru_cache


class NativeWindowView:
    """Native identity/geometry with UIA controls, never a title-based join."""
    _NATIVE = frozenset({'handle', 'process_id', 'window_text', 'rectangle',
                         'is_visible', 'is_enabled'})

    def __init__(self, native, uia):
        self._native = native
        self._uia = uia

    def __getattr__(self, name):
        return getattr(self._native if name in self._NATIVE else self._uia, name)


def _uia_from_native(handle):
    # ElementFromHandle addresses the native popup directly. A desktop-root
    # find_elements(handle=...) search would omit the same nested Qt popup.
    from pywinauto.uia_element_info import UIAElementInfo
    from pywinauto.controls.uiawrapper import UIAWrapper
    return UIAWrapper(UIAElementInfo(handle))


def native_top_windows(desktop_factory, *, backend="uia", uia_factory=None):
    native = desktop_factory(backend="win32").windows()
    if backend == "win32":
        return native
    project = uia_factory or _uia_from_native
    result = []
    for window in native:
        # UIA may retain a hidden Qt popup with is_visible=True long after
        # native HIDE. Ask the native wrapper before projecting that handle.
        if not window.is_visible():
            continue
        handle = int(window.handle)
        projected = project(handle)
        if int(projected.handle) != handle:
            raise ValueError("native/UIA window identity mismatch")
        # Native foreground verification reads GetWindowText/IsWindowVisible.
        # Keep the same identity source here: Qt's UIA Menu root can have an
        # empty Name even when that exact native HWND is titled EDRClient.
        result.append(NativeWindowView(window, projected))
    return result


# Read window identity directly from Win32. UIA enrichment is a separate step
# for consumers that need a semantic root ID.
@lru_cache(maxsize=1)
def _window_api():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    for name, args, result in (
        ("EnumWindows", (callback, wintypes.LPARAM), wintypes.BOOL),
        ("GetWindowThreadProcessId", (wintypes.HWND, ctypes.POINTER(wintypes.DWORD)), wintypes.DWORD),
        ("GetWindowTextLengthW", (wintypes.HWND,), ctypes.c_int),
        ("GetWindowTextW", (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int), ctypes.c_int),
        ("GetClassNameW", (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int), ctypes.c_int),
        ("GetWindowRect", (wintypes.HWND, ctypes.POINTER(wintypes.RECT)), wintypes.BOOL),
        ("GetWindow", (wintypes.HWND, wintypes.UINT), wintypes.HWND),
        ("GetForegroundWindow", (), wintypes.HWND),
        ("IsWindowVisible", (wintypes.HWND,), wintypes.BOOL),
        ("IsWindowEnabled", (wintypes.HWND,), wintypes.BOOL),
        ("GetDlgCtrlID", (wintypes.HWND,), ctypes.c_int),
    ):
        function = getattr(user32, name)
        function.argtypes = args
        function.restype = result
    try:
        dwm_attribute = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
        dwm_attribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD]
        dwm_attribute.restype = ctypes.c_long
    except (OSError, AttributeError):
        dwm_attribute = None
    return user32, callback, dwm_attribute


def native_window_snapshot(process_name_for_pid) -> list[dict]:
    """Visible top-level HWNDs, with Win32 class, immediate owner and geometry."""
    api, callback, dwm_attribute = _window_api()
    handles = []

    @callback
    def collect(handle, _):
        handles.append(int(handle))
        return True

    if not api.EnumWindows(collect, 0):
        raise OSError("EnumWindows failed")

    foreground = api.GetForegroundWindow()
    processes = {}
    rows = []
    for handle in handles:
        if not api.IsWindowVisible(handle):
            continue
        cloaked = wintypes.DWORD()
        if (dwm_attribute is not None
                and dwm_attribute(handle, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0
                and cloaked.value):  # DWMWA_CLOAKED
            continue
        pid = wintypes.DWORD()
        thread = api.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        if not thread or not pid.value:
            continue  # Window disappeared during the snapshot.
        title = ctypes.create_unicode_buffer(max(api.GetWindowTextLengthW(handle) + 1, 256))
        native_class = ctypes.create_unicode_buffer(256)
        api.GetWindowTextW(handle, title, len(title))
        class_read = api.GetClassNameW(handle, native_class, len(native_class))
        rect = wintypes.RECT()
        rect_read = api.GetWindowRect(handle, ctypes.byref(rect))
        owner = api.GetWindow(handle, 4)  # GW_OWNER
        control_id = api.GetDlgCtrlID(handle) or None
        enabled = bool(api.IsWindowEnabled(handle))

        if pid.value not in processes:
            processes[pid.value] = process_name_for_pid(pid.value)
        current_pid = wintypes.DWORD()
        if (api.GetWindowThreadProcessId(handle, ctypes.byref(current_pid)) != thread
                or current_pid.value != pid.value or not api.IsWindowVisible(handle)):
            continue
        if not rect_read or not class_read:
            raise OSError("Unable to read a live window's Win32 identity")
        if rect.right <= rect.left or rect.bottom <= rect.top:
            continue
        rows.append({
            "handle": handle, "title": title.value, "process_id": pid.value,
            "process_name": processes[pid.value], "class_name": native_class.value,
            "control_id": control_id, "enabled": enabled, "visible": True,
            "rectangle": {"x": rect.left, "y": rect.top,
                          "w": rect.right - rect.left, "h": rect.bottom - rect.top},
            "owner_handle": int(owner) if owner and owner != handle else None,
            "foreground": foreground == handle,
        })
    return rows


def inspect_native_windows(snapshot, *, title_re=None, process_name=None, class_name=None,
                           require_filter=False, timeout=None, interval=0.5,
                           event_source=None) -> dict:
    """Query fresh inventory; events wake the check but cannot prove liveness."""
    def failure(code, message):
        return {"ok": False, "found": False, "count": 0, "windows": [],
                "code": code, "error": message}

    if require_filter and not any((title_re, process_name, class_name)):
        return failure("window_filter_required", "At least one window filter is required")
    try:
        pattern = re.compile(title_re, re.IGNORECASE) if title_re else None
    except re.error:
        return failure("window_title_pattern_invalid", "Invalid window title regular expression")
    if timeout is not None and (not math.isfinite(timeout) or timeout < 0
                                or not math.isfinite(interval) or interval <= 0):
        return failure("window_wait_invalid", "Timeout must be non-negative and interval positive")

    def observe():
        try:
            rows = snapshot()
        except (OSError, AttributeError):
            return failure("window_inventory_unavailable", "Native window inventory is unavailable")
        matches = []
        process_unknown = False
        for row in rows:
            if pattern and not pattern.search(row["title"]):
                continue
            if class_name and row["class_name"] != class_name:
                continue
            name = row["process_name"]
            if process_name and not name:
                process_unknown = True
                continue
            if process_name and name.casefold() != process_name.casefold():
                continue
            matches.append(row)
        if not matches and process_unknown:
            return failure("window_process_unavailable", "Could not verify a matching window's process")
        result = {"ok": True, "count": len(matches), "windows": matches}
        if require_filter:
            result["found"] = bool(matches)
        return result

    if timeout is None or timeout == 0:
        result = observe()
        if timeout == 0 and result.get("ok") and not result.get("found"):
            return failure("window_wait_timeout", "timeout")
        return result

    deadline = time.monotonic() + timeout
    stream = event_source() if event_source is not None else None
    try:
        if stream is not None:
            stream.start(startup_timeout=min(timeout, 0.25))
        while True:
            result = observe()
            if result.get("found"):
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return failure("window_wait_timeout", "timeout") if result["ok"] else result
            delay = min(interval, remaining)
            if stream is not None and stream.healthy:
                stream.wait_for_event(delay)
            else:
                time.sleep(delay)
    finally:
        if stream is not None:
            stream.stop()
