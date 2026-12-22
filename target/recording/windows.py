"""Windows low-level input hooks and UI Automation event correlation.

The native hook callbacks only construct :class:`HookPacket` objects and call
the queue emitter.  Foreground ownership checks and UIA hit testing happen on
the queue worker through :class:`WindowsUIACorrelator`.
"""

from __future__ import annotations

import ctypes
import dataclasses
import hashlib
import json
import ntpath
import re
import sys
import threading
import weakref
import time
import uuid
from datetime import datetime, timezone
from typing import Callable, Mapping

from .models import (
    ACTION_EVENT_TYPES,
    window_root_identity,
    CaptureScope,
    ObservedTarget,
    RawCaptureEvent,
    RecordingModelError,
)
from .inventory import ControlInventory
from .source import CompositeHookDriver, HookPacket, QueuedCaptureSource


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _transition_evidence(packet: "HookPacket",
                         instance: dict[str, object] | None = None) -> dict[str, object]:
    """What a window event knows about the window it is reporting.

    The handle is diagnostic, never a replay selector — it identifies a window
    only within this one live session. It is kept because it is what joins a
    transition to the control inventory captured for that same window. S1
    (design 09 §4): the recorded window instance and the timeline event that
    observed this transition ride along, so downstream consumers can correlate
    by instance instead of re-deriving one from raw handles.
    """
    evidence: dict[str, object] = {"foregroundPid": packet.native.get("pid")}
    handle = packet.native.get("handle")
    if isinstance(handle, int) and not isinstance(handle, bool):
        evidence["handle"] = handle
    if instance:
        if instance.get("instanceId"):
            evidence["windowInstanceId"] = instance["instanceId"]
        if instance.get("timelineEventId"):
            evidence["windowTimelineEventId"] = instance["timelineEventId"]
    return evidence


def _executable_in_root(executable: str, root: str) -> bool:
    normalized = ntpath.normcase(executable)
    base = ntpath.normcase(root.rstrip("\\/"))
    return bool(base and normalized.startswith(base + "\\"))


def _native_window_at(user32: object, x: int, y: int) -> dict[str, object] | None:
    """Read the top-level HWND actually receiving input at a screen point."""
    from ctypes import wintypes

    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    hit = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    if not hit:
        return None
    handle = user32.GetAncestor(hit, 2) or hit  # GA_ROOT
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
    if not pid.value:
        return None
    length = max(0, int(user32.GetWindowTextLengthW(handle)))
    title = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(handle, title, length + 1)
    return {"handle": int(handle), "pid": int(pid.value), "windowTitle": title.value}


class WindowsLowLevelHookDriver:
    """Own WH_MOUSE_LL/WH_KEYBOARD_LL hooks on a dedicated message-loop thread."""

    WH_KEYBOARD_LL = 13
    WH_MOUSE_LL = 14
    WM_QUIT = 0x0012
    WM_KEYDOWN = 0x0100
    WM_KEYUP = 0x0101
    WM_SYSKEYDOWN = 0x0104
    WM_SYSKEYUP = 0x0105
    WM_LBUTTONDOWN = 0x0201
    WM_LBUTTONUP = 0x0202
    WM_RBUTTONDOWN = 0x0204
    WM_RBUTTONUP = 0x0205
    WM_MBUTTONDOWN = 0x0207
    WM_MBUTTONUP = 0x0208
    WM_MOUSEWHEEL = 0x020A

    _KEYS = {
        0x08: "BACKSPACE", 0x09: "TAB", 0x0D: "ENTER", 0x1B: "ESCAPE",
        0x20: "SPACE", 0x21: "PAGEUP", 0x22: "PAGEDOWN", 0x23: "END",
        0x24: "HOME", 0x25: "LEFT", 0x26: "UP", 0x27: "RIGHT",
        0x28: "DOWN", 0x2E: "DELETE",
    }
    _MODIFIER_VKS = frozenset({0x10, 0x11, 0x12, 0x5B, 0x5C})

    def __init__(self) -> None:
        self._emit: Callable[[HookPacket], None] | None = None
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self._startup_error: Exception | None = None
        self._mouse_hook = None
        self._keyboard_hook = None
        self._callbacks: tuple[object, object] | None = None

    def _modifiers(self, user32) -> tuple[str, ...]:
        active = []
        for code, name in ((0x11, "CTRL"), (0x12, "ALT"), (0x10, "SHIFT"), (0x5B, "META"), (0x5C, "META")):
            if user32.GetAsyncKeyState(code) & 0x8000 and name not in active:
                active.append(name)
        return tuple(active)

    def _key_name(self, vk_code: int) -> str | None:
        if vk_code in self._KEYS:
            return self._KEYS[vk_code]
        if 0x70 <= vk_code <= 0x87:
            return f"F{vk_code - 0x6F}"
        if 0x30 <= vk_code <= 0x39 or 0x41 <= vk_code <= 0x5A:
            return chr(vk_code)
        return None

    def _run(self) -> None:  # pragma: no cover - exercised on Windows acceptance target
        try:
            if sys.platform != "win32":
                raise RecordingModelError(
                    "recording_capture_unavailable",
                    "Windows low-level hooks require win32",
                    path="scope.backend",
                )
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            ULONG_PTR = ctypes.c_size_t

            class MSLLHOOKSTRUCT(ctypes.Structure):
                _fields_ = [
                    ("pt", wintypes.POINT), ("mouseData", wintypes.DWORD),
                    ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ULONG_PTR),
                ]

            class KBDLLHOOKSTRUCT(ctypes.Structure):
                _fields_ = [
                    ("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                    ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ULONG_PTR),
                ]

            hook_proc = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t
            )
            user32.SetWindowsHookExW.argtypes = [
                ctypes.c_int, hook_proc, ctypes.c_void_p, wintypes.DWORD,
            ]
            user32.SetWindowsHookExW.restype = ctypes.c_void_p
            user32.CallNextHookEx.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_ssize_t,
            ]
            user32.CallNextHookEx.restype = ctypes.c_ssize_t
            user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
            user32.UnhookWindowsHookEx.restype = wintypes.BOOL
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = ctypes.c_void_p

            def mouse_callback(code, message, pointer):
                if code >= 0 and self._emit is not None and message in {
                    self.WM_LBUTTONDOWN, self.WM_LBUTTONUP,
                    self.WM_RBUTTONDOWN, self.WM_RBUTTONUP,
                    self.WM_MBUTTONDOWN, self.WM_MBUTTONUP, self.WM_MOUSEWHEEL,
                }:
                    data = ctypes.cast(pointer, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    button = {
                        self.WM_LBUTTONDOWN: "left", self.WM_LBUTTONUP: "left",
                        self.WM_RBUTTONDOWN: "right", self.WM_RBUTTONUP: "right",
                        self.WM_MBUTTONDOWN: "middle", self.WM_MBUTTONUP: "middle",
                    }.get(message)
                    native = {}
                    kind = "pointer_up"
                    if message in {
                        self.WM_LBUTTONDOWN, self.WM_RBUTTONDOWN, self.WM_MBUTTONDOWN,
                    }:
                        kind = "pointer_down"
                    elif message == self.WM_MOUSEWHEEL:
                        kind = "scroll"
                        delta = ctypes.c_short((data.mouseData >> 16) & 0xFFFF).value
                        native = {"delta": int(delta)}
                    try:
                        # Pin the receiving HWND at hook time. The queue may
                        # process a click after it opens/closes a window, when
                        # a fresh point hit-test would answer a different one.
                        native["window"] = _native_window_at(user32, int(data.pt.x), int(data.pt.y))
                    except Exception:
                        native["window"] = None
                    self._emit(HookPacket(
                        kind=kind,
                        monotonic_ms=int(time.monotonic() * 1000),
                        wall_time=_utc_now(),
                        screen_point=(int(data.pt.x), int(data.pt.y)),
                        button=button,
                        modifiers=self._modifiers(user32),
                        native=native,
                    ))
                return user32.CallNextHookEx(None, code, message, pointer)

            def keyboard_callback(code, message, pointer):
                if code >= 0 and message in {self.WM_KEYUP, self.WM_SYSKEYUP} and self._emit is not None:
                    data = ctypes.cast(pointer, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    vk_code = int(data.vkCode)
                    if vk_code in self._MODIFIER_VKS:
                        return user32.CallNextHookEx(None, code, message, pointer)
                    key = self._key_name(vk_code)
                    modifiers = self._modifiers(user32)
                    # Never enqueue ordinary character input.  Text is read as
                    # a final UIA value by a commit observer, not from keystrokes.
                    command_modifiers = set(modifiers).intersection({"CTRL", "ALT", "META"})
                    textual = (
                        key is None
                        or key in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
                    ) and not command_modifiers
                    if textual:
                        self._emit(HookPacket(
                            kind="text_activity",
                            monotonic_ms=int(time.monotonic() * 1000),
                            wall_time=_utc_now(),
                        ))
                    elif key:
                        self._emit(HookPacket(
                            kind="key_command",
                            monotonic_ms=int(time.monotonic() * 1000),
                            wall_time=_utc_now(),
                            key=key,
                            modifiers=modifiers,
                        ))
                return user32.CallNextHookEx(None, code, message, pointer)

            mouse_proc = hook_proc(mouse_callback)
            keyboard_proc = hook_proc(keyboard_callback)
            self._callbacks = (mouse_proc, keyboard_proc)
            module = kernel32.GetModuleHandleW(None)
            self._mouse_hook = user32.SetWindowsHookExW(self.WH_MOUSE_LL, mouse_proc, module, 0)
            self._keyboard_hook = user32.SetWindowsHookExW(self.WH_KEYBOARD_LL, keyboard_proc, module, 0)
            if not self._mouse_hook or not self._keyboard_hook:
                raise OSError(ctypes.get_last_error(), "SetWindowsHookExW failed")
            self._thread_id = int(kernel32.GetCurrentThreadId())
            self._ready.set()
            message = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        except Exception as exc:
            self._startup_error = exc
            self._ready.set()
        finally:
            if sys.platform == "win32":
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                for hook in (self._mouse_hook, self._keyboard_hook):
                    if hook:
                        user32.UnhookWindowsHookEx(hook)

    def start(self, emit: Callable[[HookPacket], None]) -> None:
        self._emit = emit
        self._ready.clear()
        self._startup_error = None
        self._thread = threading.Thread(target=self._run, name="edr-ga-windows-hooks", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5):
            raise RecordingModelError("recording_permission_missing", "Windows hook startup timed out")
        if self._startup_error is not None:
            raise RecordingModelError(
                "recording_permission_missing",
                str(self._startup_error),
                path="recording.permissions",
            )

    def stop(self) -> None:
        if self._thread_id is not None and sys.platform == "win32":
            ctypes.WinDLL("user32", use_last_error=True).PostThreadMessageW(
                self._thread_id, self.WM_QUIT, 0, 0
            )
        if self._thread is not None:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                raise RuntimeError("Windows hook thread did not stop")


class WindowsUIAResolver:
    """Resolve foreground ownership and one UIA element for a hook packet."""

    strict_point_ownership = True

    def __init__(self, backend: object | None = None) -> None:
        # The automation backend, when the server supplies it. Scope seeding
        # asks it for the window list rather than enumerating the desktop a
        # second time.
        self._backend = backend

    def foreground(self) -> Mapping[str, object]:  # pragma: no cover - Windows only
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hwnd = user32.GetForegroundWindow()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        length = user32.GetWindowTextLengthW(hwnd)
        title = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title, length + 1)
        import psutil

        return {
            "processName": psutil.Process(pid.value).name(),
            "windowTitle": title.value,
            "pid": int(pid.value),
            "handle": int(hwnd),
        }

    def _describe(self, wrapper) -> Mapping[str, object]:  # pragma: no cover - Windows only
        info = wrapper.element_info
        rectangle = wrapper.rectangle()
        protected = getattr(info, "is_password", None)
        if protected is None:
            try:
                protected = bool(wrapper.legacy_properties().get("IsPassword"))
            except Exception:
                protected = None
        value = None
        if protected is False:
            try:
                value = wrapper.iface_value.CurrentValue
            except Exception:
                try:
                    value = wrapper.window_text()
                except Exception:
                    pass
        toggle_state = None
        try:
            toggle_state = bool(wrapper.get_toggle_state())
        except Exception:
            pass
        selected = None
        try:
            selected = bool(wrapper.is_selected())
        except Exception:
            pass
        ancestry = []
        try:
            parent = wrapper.parent()
            for _ in range(6):
                if parent is None:
                    break
                parent_info = parent.element_info
                item = {
                    "controlType": getattr(parent_info, "control_type", None),
                    "automationId": getattr(parent_info, "automation_id", None),
                    "name": getattr(parent_info, "name", None),
                }
                ancestry.append({
                    key: str(value) for key, value in item.items()
                    if value not in (None, "")
                })
                parent = parent.parent()
        except Exception:
            ancestry = []
        return {
            "ownerPid": getattr(info, "process_id", None),
            "controlType": getattr(info, "control_type", None),
            "automationId": getattr(info, "automation_id", None),
            "text": getattr(info, "name", None),
            "rect": [rectangle.left, rectangle.top, rectangle.right, rectangle.bottom],
            "protected": protected,
            "value": value,
            "toggleState": toggle_state,
            "selected": selected,
            "ancestry": ancestry,
            "_nativeElement": wrapper,
        }

    #: Directories applications are installed into. An executable's first
    #: directory beneath one of these is the application, the way a `.app`
    #: bundle is on macOS.
    _PROGRAM_ROOT_VARS = (
        "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData",
    )

    @classmethod
    def _install_root(cls, executable: str) -> str | None:
        """The directory that holds one application, given one of its exes."""
        import os as _os
        from pathlib import PureWindowsPath

        path = PureWindowsPath(executable)
        roots = [
            _os.environ.get(name) for name in cls._PROGRAM_ROOT_VARS
        ]
        roots.append(
            str(PureWindowsPath(_os.environ.get("LOCALAPPDATA", ""), "Programs"))
            if _os.environ.get("LOCALAPPDATA") else None
        )
        lowered = str(path).lower()
        best = None
        for root in roots:
            if not root:
                continue
            prefix = root.rstrip("\\/").lower() + "\\"
            if not lowered.startswith(prefix):
                continue
            remainder = str(path)[len(prefix):].split("\\")
            if not remainder or not remainder[0]:
                continue
            candidate = str(PureWindowsPath(root, remainder[0]))
            # Prefer the deepest matching root: Program Files (x86) is not a
            # subdirectory of Program Files, but LOCALAPPDATA\Programs is a
            # subdirectory of LOCALAPPDATA-derived roots on some layouts.
            if best is None or len(candidate) > len(best):
                best = candidate
        if best is not None:
            return best
        parent = path.parent
        return str(parent) if str(parent) not in ("", ".") else None

    def application_root(self, process_name: str) -> str | None:
        """The installation directory shared by one application's processes."""
        try:
            import psutil
        except Exception:
            return None
        expected = str(process_name or "").lower().removesuffix(".exe")
        if not expected:
            return None
        # Recording starts from a connected/locked window. Anchor the root
        # to that exact owner instead of the first same-named process in the
        # machine's process table.
        get_lock = getattr(self._backend, "get_window_lock", None)
        lock = get_lock().get("lock") if callable(get_lock) else None
        locked_pid = lock.get("pid") if isinstance(lock, Mapping) else None
        if isinstance(locked_pid, int) and not isinstance(locked_pid, bool):
            try:
                owner = psutil.Process(locked_pid)
                if owner.name().lower().removesuffix(".exe") != expected:
                    return None
                return self._install_root(owner.exe())
            except Exception:
                return None
        roots: set[str] = set()
        for proc in psutil.process_iter(["name", "exe"]):
            try:
                name = str(proc.info.get("name") or "").lower().removesuffix(".exe")
                if name != expected:
                    continue
                executable = str(proc.info.get("exe") or "")
                if executable:
                    root = self._install_root(executable)
                    if root:
                        roots.add(root)
            except Exception:
                continue
        return next(iter(roots)) if len(roots) == 1 else None

    @staticmethod
    def process_pid_belongs_to_root(pid: int, root: str) -> bool:
        """Check one observed owner, not any same-named running process."""
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False
        try:
            import psutil
            executable = psutil.Process(pid).exe()
        except Exception:
            return False
        return _executable_in_root(str(executable or ""), root)

    def process_belongs_to_root(self, process_name: str, root: str) -> bool | None:
        """Is a running process of this name installed under `root`?

        Returns None when no process of that name is running, which is a
        different answer from "no": a process the recording has not seen yet
        must stay undecided rather than be rejected permanently.
        """
        try:
            import psutil
        except Exception:
            return None
        expected = str(process_name or "").lower().removesuffix(".exe")
        if not expected or not root:
            return None
        prefix = root.rstrip("\\/").lower() + "\\"
        seen = False
        for proc in psutil.process_iter(["name", "exe"]):
            try:
                name = str(proc.info.get("name") or "").lower().removesuffix(".exe")
                if name != expected:
                    continue
                seen = True
                executable = str(proc.info.get("exe") or "")
                if executable and executable.lower().startswith(prefix):
                    return True
            except Exception:
                continue
        return False if seen else None

    def application_process_names(self, process_name: str) -> list[str]:
        """Process names belonging to the same application as `process_name`.

        A Windows application is not one process. HiSec installs its agent and
        its client as separate executables under one installation directory,
        and its primary flow crosses from one to the other: the agent's window
        opens the security centre, which is a different process. Scoping a
        recording to a single process name drops everything the user does
        after that crossing, while the installation directory keeps unrelated
        applications out — the same boundary the macOS side draws with a
        bundle.

        Returns an empty list when the application cannot be resolved, leaving
        the caller with single-process behaviour rather than a wider scope
        chosen by accident.
        """
        try:
            import psutil
        except Exception:
            return []
        root = self.application_root(process_name)
        if not root:
            return []
        prefix = root.rstrip("\\/").lower() + "\\"
        names: set[str] = set()
        for proc in psutil.process_iter(["name", "exe"]):
            try:
                executable = str(proc.info.get("exe") or "")
                if executable and executable.lower().startswith(prefix):
                    names.add(str(proc.info.get("name") or "").lower().removesuffix(".exe"))
            except Exception:
                continue
        names.discard("")
        return sorted(names)

    def windows(self) -> list[Mapping[str, object]]:  # pragma: no cover - Windows only
        """Top-level windows with their owning process, for scope seeding.

        This reuses the backend's own window enumeration rather than walking
        the desktop again. A second implementation of the same query is how the
        seed silently came back empty while `list_windows` was returning eight
        windows on the same machine.
        """
        listing = self._backend.list_windows() if self._backend is not None else None
        if not isinstance(listing, Mapping) or not listing.get("ok"):
            raise RecordingModelError(
                "recording_scope_seed_failed",
                f"window enumeration failed: {listing}",
                path="scope.seed",
            )
        items = listing.get("windows")
        if not isinstance(items, list):
            raise RecordingModelError(
                "recording_scope_seed_failed",
                "window enumeration returned no windows array",
                path="scope.seed",
            )
        import psutil

        names: dict[int, str] = {}
        found: list[Mapping[str, object]] = []
        for window in items:
            if not isinstance(window, Mapping):
                continue
            pid = window.get("process_id") or window.get("pid")
            if pid is None:
                continue
            pid = int(pid)
            if pid not in names:
                try:
                    names[pid] = psutil.Process(pid).name()
                except Exception:
                    names[pid] = ""
            entry: dict[str, object] = {
                "title": str(window.get("title") or ""),
                "pid": pid,
                "processName": names[pid],
            }
            # The handle the enumeration already carries. Dropping it forced
            # every already-open window to be tracked by title, which is the
            # one identity this application changes underneath us.
            handle = window.get("handle")
            if isinstance(handle, int) and not isinstance(handle, bool):
                entry["handle"] = handle
            found.append(entry)
        return found

    def control_tree(self, handle: int, max_depth: int = 12) -> Mapping[str, object] | None:
        """The full control tree of one window, addressed by handle.

        Deliberately does not go through connect/lock: this runs while the
        user is recording, and taking the backend's connection or raising the
        window would change the very flow being captured.
        """
        if self._backend is None:
            return None
        dump = getattr(self._backend, "dump_tree_for_window", None)
        if not callable(dump):
            return None
        result = dump(int(handle), max_depth=max_depth)
        return result if isinstance(result, Mapping) else None

    def window_at(self, x: int, y: int) -> Mapping[str, object] | None:  # pragma: no cover - Windows only
        native = _native_window_at(ctypes.WinDLL("user32", use_last_error=True), x, y)
        return self.window_from_native(native)

    def window_from_native(self, native: Mapping[str, object] | None) -> Mapping[str, object] | None:
        """Add the process name on the worker, never inside the hook callback."""
        if not isinstance(native, Mapping):
            return None
        pid = native.get("pid")
        handle = native.get("handle")
        if (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
                or not isinstance(handle, int) or isinstance(handle, bool) or handle <= 0):
            return None
        try:
            import psutil
            process_name = psutil.Process(pid).name()
        except Exception:
            return None
        return {**native, "processName": process_name}

    def native_window_is_alive(self, handle: int, pid: int) -> bool | None:
        """Exact current HWND/PID liveness, independent of queued HIDE/DESTROY.

        The release packet is ahead of those lifecycle packets in the queue,
        while its slow UIA hit test may run after the window destroyed itself.
        A process-name enrichment is not a window-liveness probe.
        """
        from ctypes import wintypes
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.IsWindow.argtypes = [wintypes.HWND]
            user32.IsWindow.restype = wintypes.BOOL
            if not user32.IsWindow(handle):
                return False
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            if not user32.GetWindowThreadProcessId(handle, ctypes.byref(owner)):
                return None
            return int(owner.value) == pid
        except Exception:
            return None

    def element_at(self, x: int, y: int) -> Mapping[str, object] | None:  # pragma: no cover - Windows only
        from pywinauto import Desktop

        wrapper = Desktop(backend="uia").from_point(x, y)
        return self._describe(wrapper)

    def refresh(self, target: Mapping[str, object]) -> Mapping[str, object]:  # pragma: no cover - Windows only
        return self._describe(target["_nativeElement"])

    def focused(self) -> Mapping[str, object] | None:  # pragma: no cover - Windows only
        from pywinauto import Desktop

        hwnd = ctypes.WinDLL("user32", use_last_error=True).GetForegroundWindow()
        window = Desktop(backend="uia").window(handle=hwnd)
        for wrapper in (window, *window.descendants()):
            try:
                if wrapper.has_keyboard_focus():
                    return self._describe(wrapper)
            except Exception:
                continue
        return None


def _same_name_sibling_count(target_data: Mapping[str, object] | None) -> int | None:
    """Count siblings (incl. this control) sharing its (control_type, text).

    Only meaningful for weak-identity controls (no automationId/identifier):
    it is the one stable signal that distinguishes a uniquely-resolvable chain
    from a genuinely ambiguous multi-row-same-name target. Returns ``None``
    when the count cannot be read (unknown) -- the compiler must not invent an
    ambiguity signal it does not have.
    """
    if not target_data or "_nativeElement" not in target_data:
        return None
    text = str(target_data.get("text") or "").strip()
    ctype = str(target_data.get("controlType") or "").strip()
    if not text or not ctype:
        return None
    wrapper = target_data.get("_nativeElement")
    try:
        parent = wrapper.parent()
    except Exception:
        return None
    if parent is None:
        return None
    count = 0
    try:
        for sibling in parent.children():
            try:
                info = sibling.element_info
                if (
                    str(info.name or "").strip() == text
                    and str(info.control_type or "").strip() == ctype
                ):
                    count += 1
            except Exception:
                continue
    except Exception:
        return None
    return count or None


class WindowsUIACorrelator:
    def __init__(
        self,
        resolver: WindowsUIAResolver | None = None,
        *,
        double_click_ms: int | None = None,
        drag_threshold: tuple[int, int] | None = None,
        transition_attribution_ms: int = 120_000,
        transition_lookback_ms: int = 3000,
        scroll_gesture_ms: int = 500,
        inventory: object | None = None,
    ) -> None:
        self._resolver = resolver or WindowsUIAResolver()
        # Whole-window control capture, when the session wants it. It owns its
        # own thread; requesting a walk from here is a queue push, never the
        # walk itself, because this method runs on the correlation path.
        self._inventory = inventory
        self._active_edit: Mapping[str, object] | None = None
        self._edit_dirty = False
        self._pending_click: tuple[int, str, str, str] | None = None
        self._pending_press: dict[str, object] | None = None
        self._last_action_causal_id: str | None = None
        self._last_action_ms: int | None = None
        self._pending_scroll: dict[str, object] | None = None
        if scroll_gesture_ms < 0:
            raise ValueError("scroll_gesture_ms must be non-negative")
        self._scroll_gesture_ms = scroll_gesture_ms
        # Windows this recording caused to open.  Input inside them belongs to
        # the flow being recorded even though their titles cannot match the
        # scope regex the user supplied for the entry window.
        #
        # Title is the fallback identity, kept for windows a source cannot
        # report a native handle for.  It is unreliable on its own: a title
        # can change after admission (an edited document gains "*", a tab
        # switches) and drop the window right back out of scope, and two
        # windows can legitimately share a title and get confused for each
        # other.  A native window handle (HWND / CGWindowNumber) does not
        # have either problem, so it is checked first wherever a source can
        # supply one.
        self._derived_scope_titles: set[str] = set()
        self._derived_scope_handles: set[int] = set()
        self.out_of_scope_events = 0
        # Screen rect of the recorder's own always-on-top UI, when it has
        # one.  Input that lands here never reached the target application,
        # so it must not be recorded as though it had.
        self._recorder_ui_rect: tuple[int, int, int, int] | None = None
        self.recorder_ui_events = 0
        # C08: clicks the recorder's own buttons consumed.  Panel buttons
        # report through the callbacks (service side) right before their
        # down/up packets reach this correlator, so a mark window tells
        # control input apart from input the panel swallowed while the user
        # was aiming at the target.  The raw occlusion count keeps both.
        self.recorder_control_events = 0
        self._recorder_control_marks: list[int] = []
        # Clicks that landed on nothing the application can name.
        self.unidentified_target_events = 0
        # Sibling process names admitted alongside `scope.process_name`,
        # resolved at seed time from the application the scope names. An
        # application is not one process — HiSec's own flow crosses from its
        # agent to its client — so scoping to a single process name drops
        # everything after that crossing.
        self._scope_process_names: set[str] = set()
        self.scope_process_names: tuple[str, ...] = ()
        # The application's installation directory, resolved once at seed.
        # It is the invariant the process set is derived from: which
        # executables are *running* changes during the very flow being
        # recorded, where they are installed does not.
        self._scope_root: str | None = None
        # Decisions already made about a process name, so an answer costs one
        # process scan per name rather than one per event. Only definite
        # answers are cached; "not running yet" stays undecided.
        self._process_scope_cache: dict[str, bool] = {}
        # Every window of the application this capture saw, in the order it
        # first appeared, with the action that opened it. Control identity is
        # not always available — an application that does not expose its
        # accessibility tree yields only anonymous groups — but which pages
        # existed and how each was reached still describes the flow.
        self.window_registry: list[dict[str, object]] = []
        self._window_index: dict[object, dict[str, object]] = {}
        # S1 (design doc 09 §4): recorded window instances and the append-only
        # timeline of native lifecycle facts. `handle` is only a tracking key
        # within one continuous observation; after a DESTROY the key is
        # retired, so the same HWND reappearing is a NEW instance while a
        # HIDE->SHOW of a live window stays the same one. The timeline keeps
        # the native kind verbatim (shown/hidden/destroyed — never the old
        # opened/closed projection), a unified ingress `order`, and the
        # observed monotonicMs untouched even when events arrive out of
        # order. Association labels name the SOURCE of a link
        # (temporal_forward/temporal_backfill/unknown); they are never
        # "explicit" and never claim direct causation.
        self.window_timeline: dict[str, object] = {
            "schema": "edr.recorded-window-timeline/v1",
            "events": [],
            "coverage": {"destroyEvents": "supported", "droppedEvents": 0},
        }
        self._instance_seq = 0
        # handle -> instanceId; entries are REMOVED on destroy so a reused
        # handle cannot inherit the old instance.
        self._instance_by_handle: dict[int, str] = {}
        # (title-key fallback) -> instanceId for windows a source cannot
        # report a handle for. Same lifetime rules as _window_index keys.
        self._instance_by_title: dict[tuple, str] = {}
        # instance -> last trusted owner pid (forward identity evidence for
        # design 09 §4.2; compared on every observation of a live handle).
        self._instance_owner_pid: dict[str, int] = {}
        # C05 (design 11 §5.2): instances retired by DESTROY with the handle
        # NOT yet re-observed. A control-tree walk still in flight when its
        # instance is destroyed can only have read the live instance's tree
        # (a dead HWND cannot be walked), so superseding that walk drops the
        # ONLY snapshot of a short-lived menu the user already acted on
        # (live REC-647312 4th menu click had no frame). Until the handle is
        # reused, its authority answer keeps naming the retired instance;
        # once reused, the entry is gone and the 0517 P1-2 discard applies.
        self._retired_unreused: dict[int, str] = {}
        # No-hook loss accounting: the coverage block must declare dropped
        # window events rather than pretend continuity.
        self._dropped_window_events = 0
        # 无 SHOW 期记录的 DESTROY 明细(环境噪音 vs 目标流失的区分,
        # 0002 口径):droppedEvents 总数语义不变(0517),明细供消费者
        # 判读。driver 侧同名计数由 source 聚合。
        self.unattributed_destroy_events = 0
        # Review 0627 P2: event.sequence is the RAW-OUTPUT contiguous number
        # (advanced only when an event is actually produced), NOT the receive
        # order. The timeline's ingressSequence must be a true receive order:
        # one increment per correlate() invocation, whether or not the packet
        # produces an event (SHOW/HIDE refused as unbound still count).
        self._ingress_counter = 0
        self._current_ingress = None
        #: Whether this platform's hook delivers native destroy facts. The
        #: Windows subclass value is backed by the WinEvent DESTROY hook;
        #: subclasses whose hook contract does not must override (design 09
        #: §4.1 -- coverage may never claim continuity unproven).
        self.destroy_events_capability = "supported"
        # Why recent input was not recorded, with the window it resolved to.
        # A bare count says a capture was short; it never says whether the
        # recorder misjudged which window the user was in.
        self.rejections: list[dict[str, object]] = []
        # Windows seen opening before the action that caused them existed.
        self._windows_awaiting_cause: list[tuple[int, dict[str, object]]] = []
        # Input that belonged to some other application entirely.
        self.foreign_app_events = 0
        if transition_attribution_ms < 0:
            raise ValueError("transition_attribution_ms must be non-negative")
        if transition_lookback_ms < 0:
            raise ValueError("transition_lookback_ms must be non-negative")
        # Forward: the action already happened and we are waiting for its
        # effect, so only another action ends its claim. Backward: the window
        # already existed, and blaming it on whatever the user did next is a
        # guess that has to stay tightly bounded.
        self._transition_attribution_ms = transition_attribution_ms
        self._transition_lookback_ms = transition_lookback_ms
        self._drag_threshold = drag_threshold if drag_threshold is not None else self._system_drag_threshold()
        if (
            not isinstance(self._drag_threshold, tuple) or len(self._drag_threshold) != 2
            or not all(
                isinstance(value, int) and not isinstance(value, bool) and value >= 1
                for value in self._drag_threshold
            )
        ):
            raise ValueError("drag_threshold must be two positive integers")
        if double_click_ms is not None and (
            not isinstance(double_click_ms, int) or isinstance(double_click_ms, bool)
            or not 1 <= double_click_ms <= 5000
        ):
            raise ValueError("double_click_ms must be an integer in [1, 5000]")
        self._double_click_ms = (
            double_click_ms if double_click_ms is not None
            else self._system_double_click_ms()
        )

    @staticmethod
    def _system_double_click_ms() -> int:
        try:
            if sys.platform == "win32":
                value = int(ctypes.WinDLL("user32", use_last_error=True).GetDoubleClickTime())
                if 1 <= value <= 5000:
                    return value
            if sys.platform == "darwin":
                from AppKit import NSEvent

                value = round(float(NSEvent.doubleClickInterval()) * 1000)
                if 1 <= value <= 5000:
                    return value
        except Exception:
            pass
        return 500

    @staticmethod
    def _system_drag_threshold() -> tuple[int, int]:
        """Read the OS drag threshold so a shaky click is not recorded as a drag."""
        try:
            if sys.platform == "win32":
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                width = int(user32.GetSystemMetrics(68))  # SM_CXDRAG
                height = int(user32.GetSystemMetrics(69))  # SM_CYDRAG
                if width >= 1 and height >= 1:
                    return width, height
        except Exception:
            pass
        return 4, 4

    @staticmethod
    def _cursor_position() -> tuple[int, int] | None:  # pragma: no cover - Windows only
        if sys.platform != "win32":
            return None
        from ctypes import wintypes

        point = wintypes.POINT()
        if not ctypes.WinDLL("user32", use_last_error=True).GetCursorPos(ctypes.byref(point)):
            return None
        return int(point.x), int(point.y)

    @staticmethod
    def _process_matches(actual: object, expected: str) -> bool:
        return str(actual or "").lower().removesuffix(".exe") == expected.lower().removesuffix(".exe")

    def _process_in_scope(self, actual: object, scope: CaptureScope,
                          pid: object = None) -> bool:
        """Does this process belong to the application the scope names?

        The scope's own process always qualifies. Sibling processes of the
        same application qualify once seeding has resolved them; until then
        (or when the bundle cannot be resolved) this is exactly the old
        single-process behaviour.
        """
        if self._scope_root and isinstance(pid, int) and not isinstance(pid, bool):
            check_pid = getattr(self._resolver, "process_pid_belongs_to_root", None)
            if callable(check_pid):
                try:
                    return bool(check_pid(pid, self._scope_root))
                except Exception:
                    return False
        if self._process_matches(actual, scope.process_name):
            return True
        normalized = str(actual or "").lower().removesuffix(".exe")
        if not normalized:
            return False
        if normalized in self._scope_process_names:
            return True
        return self._admits_process(normalized)

    def _admits_process(self, normalized: str) -> bool:
        """Does a process that appeared *after* seeding belong to this app?

        The set of an application's processes is not fixed when recording
        starts. HiSec's client is launched by its agent part-way through the
        flow being recorded, so a set resolved once at seed time excludes
        exactly the process the user is about to work in — every click there
        was dropped as out of scope, and the window never reached the
        registry. The installation directory does not move, so membership is
        decided against that instead.
        """
        cached = self._process_scope_cache.get(normalized)
        if cached is not None:
            return cached
        if not self._scope_root:
            return False
        belongs = getattr(self._resolver, "process_belongs_to_root", None)
        if not callable(belongs):
            return False
        try:
            verdict = belongs(normalized, self._scope_root)
        except Exception:
            return False
        if verdict is None:
            # No process of that name is running, so this is not an answer.
            # Caching it would recreate the seed-time snapshot bug one name
            # at a time.
            return False
        self._process_scope_cache[normalized] = bool(verdict)
        if verdict:
            self._scope_process_names.add(normalized)
            self.scope_process_names = tuple(sorted(self._scope_process_names))
        return bool(verdict)

    @staticmethod
    def _observed(target_data: Mapping[str, object] | None) -> ObservedTarget | None:
        if not target_data:
            return None
        stable_identity = {
            key: target_data.get(key)
            for key in ("controlType", "automationId", "identifier", "text", "rect")
        }
        stable = json.dumps(stable_identity, sort_keys=True, ensure_ascii=False, default=str).encode()
        weak_identity = not (target_data.get("automationId") or target_data.get("identifier"))
        return ObservedTarget(
            snapshot_id="OBS-" + uuid.uuid4().hex,
            target_id="T0001",
            fingerprint="sha256:" + hashlib.sha256(stable).hexdigest(),
            control_type=target_data.get("controlType"),
            automation_id=target_data.get("automationId"),
            identifier=target_data.get("identifier"),
            text=target_data.get("text"),
            value=target_data.get("value"),
            rect=tuple(target_data["rect"]) if target_data.get("rect") else None,
            ancestry=tuple(
                {
                    str(key): str(value) for key, value in item.items()
                    if value is not None
                }
                for item in (target_data.get("ancestry") or [])
                if isinstance(item, Mapping)
            ),
            protected=target_data.get("protected"),
            same_name_siblings=(
                _same_name_sibling_count(target_data) if weak_identity else None
            ),
        )

    def current_target(self, scope: CaptureScope) -> ObservedTarget | None:
        """Hit-test the current pointer while preserving the recording scope."""
        foreground = self._resolver.foreground()
        if not self._process_in_scope(foreground.get("processName"), scope,
                                      foreground.get("pid")):
            return None
        try:
            if not re.search(scope.window_title, str(foreground.get("windowTitle") or "")):
                return None
        except re.error as exc:
            raise RecordingModelError(
                "recording_scope_not_unique", str(exc), path="scope.windowTitle"
            ) from exc
        point_getter = getattr(self._resolver, "cursor_position", None)
        point = point_getter() if callable(point_getter) else self._cursor_position()
        if point is None:
            return None
        return self._observed(self._resolver.element_at(*point))

    @classmethod
    def _stable_identity(cls, target_data: Mapping[str, object] | None) -> dict[str, object] | None:
        """Semantic identity of a control, without observation-local IDs."""
        observed = cls._observed(target_data)
        if observed is None:
            return None
        return {
            "controlType": observed.control_type,
            "automationId": observed.automation_id,
            "identifier": observed.identifier,
            "text": observed.text,
            "ancestry": [dict(item) for item in observed.ancestry],
            "fingerprint": observed.fingerprint,
            "rect": list(observed.rect) if observed.rect else None,
        }

    def _drag_input(
        self,
        press: Mapping[str, object] | None,
        packet: HookPacket,
        target_data: Mapping[str, object] | None,
    ) -> dict[str, object] | None:
        """Classify a press/release pair as a drag once it clears the OS threshold."""
        if press is None or press.get("observed") is None:
            return None
        if press.get("button") != (packet.button or "left"):
            return None
        start = press.get("point")
        end = tuple(packet.screen_point or ())
        if not isinstance(start, tuple) or len(start) != 2 or len(end) != 2:
            return None
        if (
            abs(end[0] - start[0]) <= self._drag_threshold[0]
            and abs(end[1] - start[1]) <= self._drag_threshold[1]
        ):
            return None
        elapsed_ms = max(0, packet.monotonic_ms - int(press.get("monotonic_ms") or 0))
        return {
            "button": press["button"],
            "screenPoint": list(start),
            "endPoint": list(end),
            "durationSeconds": round(elapsed_ms / 1000, 3),
            "endTarget": self._stable_identity(target_data),
        }

    def _causal_id(
        self,
        event_type: str,
        packet: HookPacket,
        observed: ObservedTarget | None,
    ) -> str:
        causal_id = "CAUSE-" + uuid.uuid4().hex
        if event_type != "pointer_click" or observed is None:
            return causal_id
        button = packet.button or "left"
        previous = self._pending_click
        if (
            previous is not None
            and 0 <= packet.monotonic_ms - previous[0] <= self._double_click_ms
            and previous[1] == observed.fingerprint
            and previous[2] == button
        ):
            self._pending_click = None
            return previous[3]
        self._pending_click = (
            packet.monotonic_ms, observed.fingerprint, button, causal_id,
        )
        return causal_id

    def _text_commit(
        self,
        *,
        packet: HookPacket,
        scope: CaptureScope,
        sequence: int,
        foreground: Mapping[str, object],
    ) -> RawCaptureEvent | None:
        if self._active_edit is None:
            return None
        target = self._resolver.refresh(self._active_edit)
        if not self._edit_dirty:
            self._active_edit = None
            return None
        protected = target.get("protected")
        if protected is True:
            event_input = {
                "textSource": {"kind": "env", "name": f"EDR_WD_SECRET_{sequence}"}
            }
        elif protected is False:
            event_input = {"value": target.get("value", "")}
        else:
            # Unknown sensitivity must never copy the live value.  The compiler
            # leaves this step incomplete for explicit secret review.
            event_input = {}
        self._active_edit = None
        self._edit_dirty = False
        return RawCaptureEvent(
            sequence=sequence,
            wall_time=packet.wall_time,
            monotonic_ms=packet.monotonic_ms,
            type="text_commit",
            scope=scope,
            input=event_input,
            observed_target=self._observed(target),
            evidence={"foregroundPid": foreground.get("pid")},
            causal_id="CAUSE-" + uuid.uuid4().hex,
        )

    def flush(
        self,
        scope: CaptureScope,
        sequence: int,
    ) -> RawCaptureEvent | tuple[RawCaptureEvent, ...] | None:
        """Commit the final focused value when recording stops."""
        foreground = self._resolver.foreground()
        if not self._in_scope(foreground, scope):
            return None
        # A recording can stop with the wheel still spinning; that gesture is
        # real input and must not be dropped just because nothing followed it.
        scrolled = self._flush_scroll(scope, sequence)
        if scrolled is not None:
            sequence += 1
        committed = self._text_commit(
            packet=HookPacket(
                kind="flush",
                monotonic_ms=int(time.monotonic() * 1000),
                wall_time=_utc_now(),
            ),
            scope=scope,
            sequence=sequence,
            foreground=foreground,
        )
        produced = tuple(x for x in (scrolled, committed) if x is not None)
        if not produced:
            return None
        return produced[0] if len(produced) == 1 else produced

    def seed_scope(self, scope: CaptureScope) -> tuple[str, ...]:
        """Admit the application's already-open windows before capture starts.

        Growth by causal transition only covers windows this recording opened.
        A window that was already on screen when recording began never emits an
        open event, so without seeding every click inside it is dropped — a
        live capture lost 102 of 103 events exactly that way.
        """
        self.scope_seed_error: str | None = None
        # Resolve the application's other processes first, so the window
        # filtering below admits every window of the application rather than
        # only those of the single process the scope happens to name.
        self._seed_application_processes(scope)
        enumerate_windows = getattr(self._resolver, "windows", None)
        if not callable(enumerate_windows):
            self.scope_seed_error = "resolver cannot enumerate windows"
            return ()
        try:
            windows = enumerate_windows()
        except Exception as exc:
            # Returning an empty seed silently is what made a live recording
            # drop 41 of 42 events with no indication why.
            self.scope_seed_error = f"{type(exc).__name__}: {exc}"
            return ()
        seeded = []
        for window in windows or ():
            if not isinstance(window, Mapping):
                continue
            if not self._process_in_scope(window.get("processName"), scope,
                                          window.get("pid")):
                continue
            title = window.get("title")
            if isinstance(title, str) and title:
                seeded.append(title)
            handle = window.get("handle")
            if isinstance(handle, int):
                # A handle is exact; tracking the title too would let a later
                # unrelated window that happens to share it ride in on the
                # title-derived fallback, defeating the point of the handle.
                self._derived_scope_handles.add(handle)
            elif isinstance(title, str) and title:
                self._derived_scope_titles.add(title)
            # S1 (design 09 §4.2): the trusted first observation of an
            # already-open window establishes its instance HERE — manifest
            # entry, initial_observed timeline fact and inventory request all
            # name the same instance. Seeding must not leave the manifest
            # instance-less while a later input event fabricates one.
            process_name = str(window.get("processName") or "")
            title_text = title if isinstance(title, str) else ""
            instance_id, _changed = self._instance_for_new_observation(
                handle=handle if isinstance(handle, int) else None,
                title=title_text, process_name=process_name,
                pid=window.get("pid"))
            # Seed happens before any packet: no ingress sequence exists, and
            # the observation time is the REAL monotonic clock at seed time
            # (never a fabricated 0 -- review 0607 evidence-accounting note).
            self._declare_instance_observation(
                instance_id=instance_id, kind="initial_observed",
                source="initial_inventory", handle=handle,
                title=title_text, process_name=process_name,
                pid=window.get("pid"), origin="already_open",
                monotonic_ms=int(time.monotonic() * 1000))
        return tuple(seeded)

    def _request_inventory(
        self,
        window: Mapping[str, object] | None,
        *,
        reason: str,
        monotonic_ms: int | None = None,
        instance_id: str | None = None,
    ) -> None:
        """Ask for a control walk of this window. Cheap, and never raises."""
        if self._inventory is None or not window:
            return
        request = getattr(self._inventory, "request", None)
        if not callable(request):
            return
        authority = getattr(self._inventory, "instance_authority", None)
        if authority is None:
            # The correlator owns the authoritative instance index: expose it
            # so the inventory can discard walks that raced a generation
            # change (review 0517 P1-2). A handle retired by DESTROY and not
            # yet re-observed still answers with the retired instance: a walk
            # in flight could only have read that instance's live tree, so
            # superseding it would drop the only snapshot of a short-lived
            # menu (C05, design 11 §5.2). Handle reuse clears the entry.
            def _authority(handle):
                retired = self._retired_unreused.get(handle)
                if retired is not None:
                    return retired
                return self._instance_by_handle.get(handle)
            try:
                self._inventory.instance_authority = _authority
            except Exception:
                pass
        try:
            request(
                handle=window.get("handle"),
                title=str(window.get("windowTitle") or window.get("title") or ""),
                process_name=str(window.get("processName") or ""),
                monotonic_ms=monotonic_ms,
                reason=reason,
                instance_id=instance_id,
            )
        except Exception:
            # Material capture is additive: failing to collect it must never
            # cost the step that was actually recorded.
            pass

    def _timeline_append(
        self,
        *,
        kind: str,
        source: str,
        instance_id: str | None,
        monotonic_ms: int | None,
        association: str | None = None,
        associated_action_causal_id: str | None = None,
        ingress_sequence: int | None = "auto",
    ) -> dict[str, object]:
        """Append one native lifecycle fact to the window timeline.

        `order` is the unified ingress order across ALL timeline events;
        `ingressSequence` additionally records the correlation sequence the
        packet arrived under, tying window facts and business events to one
        receive order. `monotonicMs` is the observed time kept verbatim even
        when packets arrive out of order. Never projects kinds and never
        claims "explicit" (design 09 §4.3).
        """
        events = self.window_timeline["events"]
        assert isinstance(events, list)
        order = len(events) + 1
        entry: dict[str, object] = {
            "id": f"WE{order}",
            "order": order,
            "monotonicMs": int(monotonic_ms) if monotonic_ms is not None else 0,
            "kind": kind,
            "source": source,
        }
        if ingress_sequence == "auto":
            ingress_sequence = self._current_ingress
        if ingress_sequence is not None:
            entry["ingressSequence"] = int(ingress_sequence)
        if instance_id is not None:
            entry["instanceId"] = instance_id
        if associated_action_causal_id is not None:
            entry["associatedActionCausalId"] = associated_action_causal_id
            entry["association"] = association or "unknown"
        events.append(entry)
        return entry

    def _instance_for_new_observation(
        self, *, handle: int | None, title: str, process_name: str,
        pid: object = None,
    ) -> tuple[str, bool]:
        """The instance observing (re)solves to, creating one when needed.

        Returns ``(instance_id, identity_changed)``. A live handle keeps its
        instance (HIDE -> SHOW is the same window) ONLY while the trusted
        owner evidence stays the same: a pid change on the same HWND is the
        forward identity evidence design 09 §4.2 requires -- new instance,
        old history retained, no DESTROY dependency. A handle absent from
        the index (after DESTROY, or never seen) is a new instance even when
        the handle value is reused. Handle-less windows fall back to the
        (title, process) key with the same rules.
        """
        if handle is not None:
            instance_id = self._instance_by_handle.get(handle)
            if instance_id is None:
                self._instance_seq += 1
                instance_id = f"RI-{self._instance_seq:04d}"
                self._instance_by_handle[handle] = instance_id
                # Handle re-observed after DESTROY: the retired-unreused
                # grace ends here -- the 0517 P1-2 supersede rules apply
                # again for any walk still in flight against this handle.
                self._retired_unreused.pop(handle, None)
                if isinstance(pid, int) and not isinstance(pid, bool):
                    self._instance_owner_pid[instance_id] = pid
                return instance_id, False
            known_pid = self._instance_owner_pid.get(instance_id)
            new_pid = int(pid) if isinstance(pid, int) and not isinstance(pid, bool) else None
            if known_pid is not None and new_pid is not None and new_pid != known_pid:
                # Forward owner evidence: same HWND, different process
                # identity. Retire the old binding (history retained in the
                # manifest) and issue a NEW instance.
                self._instance_seq += 1
                new_id = f"RI-{self._instance_seq:04d}"
                self._instance_by_handle[handle] = new_id
                self._instance_owner_pid[new_id] = new_pid
                return new_id, True
            if new_pid is not None:
                self._instance_owner_pid[instance_id] = new_pid
            return instance_id, False
        key = ("title", process_name, title)
        instance_id = self._instance_by_title.get(key)
        if instance_id is None:
            self._instance_seq += 1
            instance_id = f"RI-{self._instance_seq:04d}"
            self._instance_by_title[key] = instance_id
            return instance_id, False
        return instance_id, False

    def _declare_instance_observation(
        self, *, instance_id: str, kind: str, source: str,
        handle: int | None, title: str, process_name: str,
        pid: object = None, origin: str = "observed_during_flow",
        monotonic_ms: int | None = None, association: str | None = None,
        associated_action_causal_id: str | None = None,
        ingress_sequence: int | str | None = "auto",
    ) -> dict[str, object]:
        """Declare ONE observation atomically: a manifest entry for the
        instance (if none exists) plus the timeline fact (design 09 §4.2
        invariant -- every instanceId a timeline fact references must have a
        manifest declaration, at EVERY entry: seed, show, hide, input). The
        manifest origin records how the instance was FIRST observed; the
        timeline fact keeps the native kind/source of THIS observation."""
        declared = any(
            w.get("instanceId") == instance_id
            for w in self.window_registry)
        if not declared:
            self._register_window(
                title=title, process_name=process_name, handle=handle,
                pid=pid, origin=origin, opened_by=associated_action_causal_id,
                appeared_ms=monotonic_ms,
            )
        return self._timeline_append(
            kind=kind, source=source, instance_id=instance_id,
            monotonic_ms=monotonic_ms, association=association,
            associated_action_causal_id=associated_action_causal_id,
            ingress_sequence=ingress_sequence)

    def _retire_instance_keys(self, *, handle: int | None, title: str,
                              process_name: str) -> None:
        """DESTROY retires the tracking key so handle reuse yields a new
        instance. The old instance's history stays in the timeline."""
        if handle is not None:
            instance_id = self._instance_by_handle.get(handle)
            if instance_id is not None:
                # Bounded: only the most recent retirement per handle is
                # retained; a full sweep keeps the dict at O(live handles).
                self._retired_unreused[handle] = instance_id
                if len(self._retired_unreused) > 256:
                    self._retired_unreused.clear()
            self._instance_by_handle.pop(handle, None)
        else:
            self._instance_by_title.pop(("title", process_name, title), None)

    def note_hook_loss(self, dropped_window_events: int) -> None:
        """Record window events the platform hook could not attribute.

        The WinEvent driver counts DESTROYs for windows it never saw shown;
        those losses must reach the final coverage block instead of being
        silently dropped at the hook layer (review 0457 P1-2c).
        """
        self._dropped_window_events += int(dropped_window_events or 0)

    def note_unattributed_destroys_total(self, cumulative: int) -> None:
        """Absorb the cumulative no-show-DESTROY total as coverage detail.

        Same absorption point as :meth:`note_hook_loss`, but takes the
        CUMULATIVE driver-side total (the source refreshes it on every
        absorbed read without consuming it): repeated recording() calls
        must not re-accumulate the same destroys into the coverage detail.
        The detail lets consumers tell desktop-wide noise from real target
        loss while droppedEvents keeps its total-loss semantics (0002).
        Without this transfer the coverage field would exist at every layer
        yet stay zero forever.
        """
        total = max(0, int(cumulative or 0))
        consumed = getattr(self, "_unattributed_destroys_consumed", 0)
        self.unattributed_destroy_events += max(0, total - consumed)
        self._unattributed_destroys_consumed = total

    def refresh_timeline_coverage(self, *, dropped_packets: int = 0) -> dict:
        """Finalize the coverage block with the losses actually observed.

        destroyEvents is declared from the platform hook's own capability;
        droppedEvents counts packets the capture queue overflowed plus window
        events the hook could not attribute (design 09 §4.1: a coverage
        statement may never claim continuity the recorder cannot prove).
        """
        coverage = self.window_timeline.get("coverage")
        if not isinstance(coverage, dict):
            coverage = {}
            self.window_timeline["coverage"] = coverage
        # The capability claim reflects what THIS correlator's platform hook
        # actually delivers. The Windows WinEvent hook observes
        # DESTROY natively; the macOS AX correlator inherits this class but
        # its hook contract does not (yet) deliver destroy facts, so it
        # overrides the capability to "unknown" rather than endorsing
        # continuity it cannot prove (review 0457: capability by backend).
        coverage["destroyEvents"] = self.destroy_events_capability
        coverage["droppedEvents"] = int(self._dropped_window_events) + int(dropped_packets)
        coverage["unattributedDestroys"] = int(self.unattributed_destroy_events)
        return dict(coverage)

    def _register_window(
        self,
        *,
        title: str,
        process_name: str,
        handle: int | None,
        pid: object,
        origin: str,
        opened_by: str | None = None,
        appeared_ms: int | None = None,
        owner_handle: int | None = None,
    ) -> None:
        """Record a window of the application, keyed by handle when there is one."""
        key = handle if handle is not None else ("title", process_name, title)
        current_instance = (
            self._instance_by_handle.get(handle)
            if handle is not None
            else self._instance_by_title.get(("title", process_name, title)))
        existing = self._window_index.get(key)
        if existing is not None and existing.get("instanceId") == current_instance:
            # Same recorded instance re-observed: refresh its lifecycle state.
            if existing.get("closed") and origin == "opened":
                # Re-opened: the flow reached this page again.
                existing["closed"] = False
                existing["reopenedBy"] = opened_by
            if opened_by is not None and existing.get("openedBy") is None:
                # The poller and the input tap feed the same queue from
                # different threads, so a window can be reported open before
                # the action that opened it has been correlated. Learning the
                # cause later is what keeps the entry from staying "opened by
                # nothing" for the rest of the recording.
                existing["openedBy"] = opened_by
            return
        # A different (or retired) instance on this key — DESTROY followed by
        # handle reuse — needs its OWN manifest declaration. The old entry
        # stays untouched: its history (how that instance was reached, when it
        # closed) is evidence about a window that no longer exists, and the
        # new instance must not inherit its identity or backrefs.
        entry: dict[str, object] = {
            "title": title,
            "processName": process_name,
            "origin": origin,
            "closed": False,
        }
        if handle is not None:
            entry["handle"] = handle
        if pid is not None:
            try:
                entry["pid"] = int(pid)  # type: ignore[arg-type]
            except Exception:
                pass
        # The action that caused this window to appear — the edge that makes
        # the registry a tree rather than a flat list. Always present, so a
        # cause learned later has somewhere to go.
        entry["openedBy"] = opened_by
        # Design 11 D2: the native owner edge, resolved to an instance ONLY
        # through the authoritative handle index. Recorded as a DECLARED
        # relation between two instances — never a merge: each window keeps
        # its own identity, and replay narrows candidates through this edge.
        # A owner handle with no known instance stays raw (ownerHandle only):
        # unknown ownership must not fabricate an instance link.
        if owner_handle is not None:
            entry["ownerHandle"] = int(owner_handle)
            owner_instance = self._instance_by_handle.get(owner_handle)
            if owner_instance is not None:
                entry["ownerInstanceId"] = owner_instance
        # S1: the manifest entry names the same recorded instance the
        # timeline just observed, so downstream consumers (snapshot
        # provenance, compiler correlation) bind by instance, not handle.
        instance_id = (
            self._instance_by_handle.get(handle)
            if handle is not None
            else self._instance_by_title.get(("title", process_name, title)))
        if instance_id is not None:
            entry["instanceId"] = instance_id
        # S1 review 0547: NO title aliasing. The native handle is the
        # authoritative association key; aliasing (process,title) to the
        # first instance let a distinct HWND borrow a sibling's identity and
        # resurrected retired instances. A handle-less input resolves via
        # _with_window's ambiguity rules instead (single live candidate =>
        # that instance; multiple/stale => honest gap, no RI).
        self._window_index[key] = entry
        self.window_registry.append(entry)
        self._request_inventory(
            {"handle": handle, "title": title, "processName": process_name},
            reason="window_changed",
            monotonic_ms=appeared_ms,
            instance_id=entry.get("instanceId"),
        )
        if opened_by is None and appeared_ms is not None:
            # A window opens on mouse-down while the click that caused it is
            # only produced on mouse-up, so looking backwards for a cause
            # finds nothing. Hold the entry open for the action that is about
            # to arrive.
            self._windows_awaiting_cause.append((appeared_ms, entry))
            del self._windows_awaiting_cause[:-16]

    def _claim_windows_awaiting_cause(self, event: RawCaptureEvent) -> None:
        """Attribute windows that appeared just before this action to it.

        This direction stays tightly bounded: the window already existed when
        the action happened, so attributing it to that action is a guess, and
        an old window must stay unattributed rather than be blamed on whatever
        the user did next. The forward direction is the opposite case and is
        bounded by the next action instead.
        """
        if not self._windows_awaiting_cause:
            return
        remaining = []
        for appeared_ms, entry in self._windows_awaiting_cause:
            gap = event.monotonic_ms - appeared_ms
            if 0 <= gap <= self._transition_lookback_ms and entry.get("openedBy") is None:
                entry["openedBy"] = event.causal_id
            elif gap < 0 or gap <= self._transition_lookback_ms:
                remaining.append((appeared_ms, entry))
        self._windows_awaiting_cause = remaining

    def _close_window(self, *, title: str, process_name: str, handle: int | None) -> None:
        key = handle if handle is not None else ("title", process_name, title)
        entry = self._window_index.get(key)
        if entry is not None:
            entry["closed"] = True

    def set_recorder_ui_rect(self, rect: tuple[int, int, int, int] | None) -> None:
        """Tell the correlator where its own always-on-top UI sits on screen."""
        self._recorder_ui_rect = tuple(int(v) for v in rect) if rect else None

    def mark_recorder_control(self) -> None:
        """Stamp that a recorder-panel button callback just fired.

        Panel buttons reach the session callbacks a beat before the hook
        delivers their down/up packets; clicks inside the mark window are
        the recorder operating itself, not the panel swallowing input the
        user aimed at the target.
        """
        now = self._monotonic_ms()
        self._recorder_control_marks.append(now)
        # ttk.Button fires its command on RELEASE, so the click's down/up
        # packets reach the hook BEFORE the callback (and thus before this
        # mark) — forward-looking classification alone miscounts the stop
        # click as recorder_ui in every capture (live REC-c0b84719: the
        # stop click at [1373,668] counted 2 despite the mark firing).
        # Reclassify: packets counted recorder_ui within the window retro-
        # actively move to recorder_control, and their rejection entries
        # are relabeled. Bounded like the marks themselves.
        for entry in self.rejections:
            if entry.get("reason") != "recorder_ui" \
                    or entry.get("retro") is True:
                continue
            point = entry.get("point")
            if point is None:
                continue
            # No per-packet timestamp is kept on rejections; the window is
            # short (2s) and the panel sits outside the target scope, so
            # any recorder_ui rejection within the last window that this
            # mark covers belongs to the button click. The marks list is
            # tiny; use the newest prior mark as the window start.
            prior = [m for m in self._recorder_control_marks
                     if m < now][-4:]
            window_start = min(prior) if prior else now - 2000
            entry["reason"] = "recorder_control"
            entry["retro"] = True
            self.recorder_control_events += 1
            if self.recorder_ui_events > 0:
                self.recorder_ui_events -= 1
        if len(self._recorder_control_marks) > 32:
            del self._recorder_control_marks[:-16]

    def _monotonic_ms(self) -> int:
        return int(time.monotonic() * 1000)

    def _is_recorder_control_click(self, packet: HookPacket) -> bool:
        """Was this packet part of a recorder-button click?

        The mark fires on the callback thread before Tk finishes dispatching
        the button's press; the low-level hook may deliver down up to a
        double-click interval earlier (button down, then callback) or the
        whole click slightly after.  A two-second window around each mark
        covers both orders without spanning unrelated clicks: a user aiming
        at the target does not click the panel twice in two seconds.
        """
        return self.in_recorder_control_window()

    def in_recorder_control_window(self) -> bool:
        """Is the current moment inside a recent recorder-button mark window?

        Shared by the correlator's own classification and the capture
        source's pause branch (whose drops never reach the correlator).
        """
        if not self._recorder_control_marks:
            return False
        now = self._monotonic_ms()
        return any(
            -2000 <= now - mark <= 2000
            for mark in self._recorder_control_marks[-4:]
        )

    def _lands_on_recorder_ui(self, packet: HookPacket) -> bool:
        rect = self._recorder_ui_rect
        point = packet.screen_point
        if rect is None or point is None:
            return False
        x, y, width, height = rect
        px, py = point
        return x <= px < x + width and y <= py < y + height

    def _seed_application_processes(self, scope: CaptureScope) -> None:
        """Admit the sibling processes of the scope's application, if known."""
        resolve = getattr(self._resolver, "application_process_names", None)
        if not callable(resolve):
            return
        try:
            names = resolve(scope.process_name) or ()
        except Exception as exc:
            # Never widen the scope on a failed lookup; single-process
            # behaviour is the safe fallback, but it must be visible.
            self.scope_seed_error = f"{type(exc).__name__}: {exc}"
            return
        admitted = {
            str(name).lower().removesuffix(".exe")
            for name in names if str(name or "")
        }
        self._scope_process_names = admitted
        self.scope_process_names = tuple(sorted(admitted))
        self._process_scope_cache = {name: True for name in admitted}
        resolve_root = getattr(self._resolver, "application_root", None)
        if callable(resolve_root):
            try:
                self._scope_root = resolve_root(scope.process_name) or None
            except Exception as exc:
                self.scope_seed_error = f"{type(exc).__name__}: {exc}"

    def _in_scope(self, foreground: Mapping[str, object], scope: CaptureScope) -> bool:
        """Is this foreground window part of the recording's scope?

        The scope starts as the user's process + window-title regex and grows
        to include every window the recording causally opened.  Without that,
        a click that opens a dialog is recorded but everything the user then
        does inside the dialog is silently dropped.
        """
        if not self._process_in_scope(foreground.get("processName"), scope,
                                      foreground.get("pid")):
            return False
        # The entry window is always checked against the user's own regex
        # first. That match must not depend on seeding having succeeded, so
        # it runs even when a handle is present.
        title = str(foreground.get("windowTitle") or "")
        try:
            if re.search(scope.window_title, title):
                return True
        except re.error as exc:
            raise RecordingModelError(
                "recording_scope_not_unique", str(exc), path="scope.windowTitle"
            )
        # A native handle is exact and immune to a title changing after the
        # window was admitted — a document gaining "*", a tab switching — so
        # it decides scope for every window beyond the entry one wherever the
        # source supplied one, ahead of the title fallback.
        handle = foreground.get("handle")
        if isinstance(handle, int) and handle in self._derived_scope_handles:
            return True
        return title in self._derived_scope_titles

    def _scroll_continues(self, packet: HookPacket) -> bool:
        """Does this notch belong to the gesture already in progress?

        Scrolling moves content under a stationary pointer, so the control the
        pointer is over changes constantly and cannot decide this. The pointer
        position, direction and cadence can.
        """
        pending = self._pending_scroll
        if pending is None or packet.kind != "scroll":
            return False
        delta = packet.native.get("delta", 0)
        if not isinstance(delta, (int, float)) or isinstance(delta, bool) or delta == 0:
            return False
        if (1 if delta > 0 else -1) != pending["sign"]:
            return False
        if packet.monotonic_ms - int(pending["last_ms"]) > self._scroll_gesture_ms:
            return False
        point, origin = packet.screen_point, pending["point"]
        if point is None or origin is None:
            return False
        return (
            abs(point[0] - origin[0]) <= self._drag_threshold[0]
            and abs(point[1] - origin[1]) <= self._drag_threshold[1]
        )

    def _flush_scroll(self, scope: CaptureScope, sequence: int) -> RawCaptureEvent | None:
        """Emit the accumulated gesture as the single event it always was."""
        pending = self._pending_scroll
        self._pending_scroll = None
        if pending is None:
            return None
        return RawCaptureEvent(
            sequence=sequence,
            wall_time=str(pending["wall_time"]),
            monotonic_ms=int(pending["last_ms"]),
            type="scroll_commit",
            scope=scope,
            input={
                "delta": pending["delta"],
                "screenPoint": list(pending["point"]),
                "notches": pending["notches"],
            },
            observed_target=pending["observed"],
            evidence={"foregroundPid": pending["pid"]},
            causal_id=str(pending["causal_id"]),
        )

    def _unbound_transition(
        self,
        packet: HookPacket,
        scope: CaptureScope,
        sequence: int,
        kind: str,
        process_name: object,
        title: object,
        instance_evidence: dict[str, object] | None = None,
    ) -> RawCaptureEvent:
        """Record a transition no action plausibly explains, without a cause.

        Dropping it would repeat the mistake this whole area keeps making:
        something the recorder saw disappears with no trace. The compiler turns
        an unbound transition into a visible incomplete step instead.
        """
        event_input: dict[str, object] = {
            "kind": kind,
            "processName": str(process_name or scope.process_name),
        }
        if isinstance(title, str) and title:
            event_input["title"] = title
        return RawCaptureEvent(
            sequence=sequence,
            wall_time=packet.wall_time,
            monotonic_ms=packet.monotonic_ms,
            type="window_transition",
            scope=scope,
            input=event_input,
            evidence=_transition_evidence(packet, instance_evidence),
            causal_id=None,
        )

    def _window_transition(
        self,
        packet: HookPacket,
        scope: CaptureScope,
        sequence: int,
    ) -> RawCaptureEvent | None:
        """Bind a platform window event to the action that caused it.

        Window scope is deliberately process-only here: a click usually opens a
        *different* window (a dialog) whose title cannot match the recording's
        window-title regex.  A transition that no recent user action explains is
        background noise rather than input, and is not recorded at all — every
        transition this recorder persists is causally bound by construction.
        """
        kind = packet.native.get("kind")
        native_kind = packet.native.get("nativeKind")
        # Native kinds ride verbatim from the platform hook; legacy sources
        # (and older tests) still speak the opened/closed projection. Accept
        # both spellings of the same fact.
        native_kind = {"show": "shown", "hide": "hidden", "destroy": "destroyed"}.get(
            native_kind or kind, native_kind)
        if kind not in {"opened", "closed"}:
            # A native-kind packet without the legacy projection still carries
            # its lifecycle meaning: show->opened, hide/destroy->closed.
            kind = {"shown": "opened", "hidden": "closed",
                    "destroyed": "closed"}.get(native_kind, kind)
        if kind not in {"opened", "closed"}:
            return None
        process_name = packet.native.get("processName")
        if not self._process_in_scope(process_name, scope, packet.native.get("pid")):
            return None
        # The scope follows the window either way. A window that opened on its
        # own is not a recorded step — nothing the user did explains it — but
        # they may well click inside it next, and dropping that input silently
        # is how a recording ends up empty.
        title = packet.native.get("title")
        handle = packet.native.get("handle")
        process_name = str(process_name or scope.process_name)
        title_text = title if isinstance(title, str) else ""
        handle_value = handle if isinstance(handle, int) else None
        # S1 timeline: the native fact lands before any association work, so
        # even unbound transitions keep their lifecycle evidence. HIDE does
        # NOT retire the instance; DESTROY does (handle reuse afterwards is a
        # new instance). A SHOW re-solving to a live handle is the SAME
        # instance's new visible phase, never a new instance.
        if native_kind is None:
            # Legacy packet without a native kind: derive it from the
            # projection. opened on a live handle = shown; closed is recorded
            # as hidden unless a destroy fact arrives separately.
            native_kind = "shown" if kind == "opened" else "hidden"
        if native_kind == "destroyed":
            instance_id = self._instance_by_handle.get(handle_value) if handle_value is not None \
                else self._instance_by_title.get(("title", process_name, title_text))
            timeline_entry = self._timeline_append(
                kind="destroyed", source="native_destroy",
                instance_id=instance_id, monotonic_ms=packet.monotonic_ms,
                ingress_sequence="auto")
            self._retire_instance_keys(handle=handle_value, title=title_text,
                                       process_name=process_name)
        else:
            # Owner-aware resolution (design 09 §4.2): a live handle keeps
            # its instance only while the trusted pid stays the same; a pid
            # change is forward identity evidence -> NEW instance plus an
            # identity_changed fact on the OLD instance. A HIDE for an
            # instance the index has never seen (SHOW lost to queue
            # overflow) is declared HERE, atomically with its manifest
            # entry -- collection must survive the lost SHOW, and the fact
            # keeps the real native_hide source (never mislabeled).
            if native_kind == "hidden" and handle_value is not None \
                    and handle_value not in self._instance_by_handle:
                instance_id = self._instance_for_new_observation(
                    handle=handle_value, title=title_text,
                    process_name=process_name,
                    pid=packet.native.get("pid"))[0]
                timeline_entry = self._declare_instance_observation(
                    instance_id=instance_id, kind="hidden",
                    source="native_hide", handle=handle_value,
                    title=title_text, process_name=process_name,
                    pid=packet.native.get("pid"),
                    origin="observed_during_flow",
                    monotonic_ms=packet.monotonic_ms)
            else:
                existed_before = (
                    handle_value in self._instance_by_handle
                    if handle_value is not None
                    else ("title", process_name,
                          title_text) in self._instance_by_title)
                instance_id, identity_changed = (
                    self._instance_for_new_observation(
                        handle=handle_value, title=title_text,
                        process_name=process_name,
                        pid=packet.native.get("pid")))
                if native_kind == "hidden":
                    timeline_kind = "hidden"
                elif identity_changed:
                    # The old instance's last observable state: its identity
                    # changed under the same HWND. History retained.
                    self._timeline_append(
                        kind="identity_changed",
                        source="native_identity_change",
                        instance_id=instance_id,
                        monotonic_ms=packet.monotonic_ms,
                        ingress_sequence="auto")
                    timeline_kind = "created"
                else:
                    timeline_kind = "shown" if existed_before else "created"
                association = None
                cause = None
                if kind == "opened" and self._last_action_causal_id is not None:
                    # Forward attribution: the most recent action MAY have
                    # caused this; a source label, never explicit, never a
                    # claim of direct causation (design 09 §4.3).
                    association = "temporal_forward"
                    cause = self._last_action_causal_id
                fact_source = ("native_hide" if native_kind == "hidden"
                               else "native_show")
                timeline_entry = self._declare_instance_observation(
                    instance_id=instance_id, kind=timeline_kind,
                    source=fact_source, handle=handle_value,
                    title=title_text, process_name=process_name,
                    pid=packet.native.get("pid"),
                    origin="opened",
                    monotonic_ms=packet.monotonic_ms,
                    association=association,
                    associated_action_causal_id=cause)
        instance_evidence = {
            "instanceId": instance_id,
            "timelineEventId": timeline_entry["id"] if timeline_entry else None,
        }
        if kind == "opened":
            self._register_window(
                title=title if isinstance(title, str) else "",
                process_name=str(process_name or scope.process_name),
                handle=handle if isinstance(handle, int) else None,
                pid=packet.native.get("pid"),
                origin="opened",
                opened_by=self._last_action_causal_id,
                appeared_ms=packet.monotonic_ms,
                owner_handle=(
                    packet.native.get("ownerHandle")
                    if isinstance(packet.native.get("ownerHandle"), int)
                    and not isinstance(packet.native.get("ownerHandle"), bool)
                    else None),
            )
        else:
            self._close_window(
                title=title if isinstance(title, str) else "",
                process_name=str(process_name or scope.process_name),
                handle=handle if isinstance(handle, int) else None,
            )
        if isinstance(handle, int):
            # A handle is exact; also title-tracking this window would let a
            # later unrelated window that happens to share the title ride in
            # on the title-derived fallback, defeating the point of the
            # handle.
            if kind == "opened":
                self._derived_scope_handles.add(handle)
            else:
                self._derived_scope_handles.discard(handle)
        elif isinstance(title, str) and title:
            if kind == "opened":
                self._derived_scope_titles.add(title)
            else:
                self._derived_scope_titles.discard(title)
        if self._last_action_causal_id is None or self._last_action_ms is None:
            return None
        latency_ms = packet.monotonic_ms - self._last_action_ms
        # What breaks causality is the user doing something else, not a
        # stopwatch. A fixed window silently discarded any window slower than
        # it — and an application's main UI can take many seconds to appear,
        # so the recording lost exactly the transitions worth asserting. The
        # last action stands as the cause until another action replaces it;
        # the elapsed time becomes evidence that sizes the replay wait rather
        # than a gate that drops the event.
        if latency_ms < 0:
            return None
        if latency_ms > self._transition_attribution_ms:
            # Far enough out that attributing it to that action would be a
            # guess. Still recorded, without a cause, so the compiler surfaces
            # it as an unbound transition instead of it vanishing.
            return self._unbound_transition(packet, scope, sequence, kind,
                                            process_name, title, instance_evidence)
        event_input: dict[str, object] = {
            "kind": kind,
            "processName": str(process_name or scope.process_name),
            # Replay waits proportionally to what the recording actually
            # observed, never on a fixed sleep.
            "timeoutSeconds": min(60.0, max(5.0, round(latency_ms * 3 / 1000, 1))),
        }
        if isinstance(title, str) and title:
            event_input["title"] = title
        return RawCaptureEvent(
            sequence=sequence,
            wall_time=packet.wall_time,
            monotonic_ms=packet.monotonic_ms,
            type="window_transition",
            scope=scope,
            input=event_input,
            evidence=_transition_evidence(packet, instance_evidence),
            causal_id=self._last_action_causal_id,
        )

    @staticmethod
    def _window_root(event: RawCaptureEvent) -> str | None:
        return window_root_identity(event.observed_target)

    def _known_roots_by_handle(self) -> dict[int, str]:
        """Snapshot-recorded window roots, keyed by handle (best effort)."""
        snapshots = getattr(self._inventory, "snapshots", None)
        if not callable(snapshots):
            return {}
        try:
            records = snapshots()
        except Exception:
            return {}
        roots: dict[int, str] = {}
        for snapshot in records or ():
            window = snapshot.get("window") if isinstance(snapshot, Mapping) else None
            if not isinstance(window, Mapping):
                continue
            handle = window.get("handle")
            root = window.get("rootAutomationId")
            if isinstance(handle, int) and not isinstance(handle, bool) \
                    and isinstance(root, str) and root:
                roots.setdefault(handle, root)
        return roots

    def _snapshot_root_for_handle(self, handle: object) -> str | None:
        if not isinstance(handle, int) or isinstance(handle, bool):
            return None
        return self._known_roots_by_handle().get(handle)

    def _with_window(self, event: RawCaptureEvent, window: Mapping[str, object]) -> RawCaptureEvent:
        """Stamp the event with the window it happened in."""
        # Pointer actions may already carry the authoritative mouse-down
        # window. Do not replace it with the possibly post-navigation window
        # observed at mouse-up.
        if isinstance(event.evidence.get("window"), Mapping):
            return event
        title = window.get("windowTitle")
        if not isinstance(title, str) or not title:
            return event
        evidence = dict(event.evidence)
        stamp: dict[str, object] = {
            "title": title,
            "processName": str(window.get("processName") or ""),
        }
        # The handle only ever identifies a window within this one live
        # session — the same title/process is what replay must re-resolve
        # against a freshly launched window later, so this is diagnostic
        # evidence, not a replay selector field.
        handle = window.get("handle")
        if isinstance(handle, int):
            stamp["handle"] = handle
        # The window stamp's root must name THE WINDOW THE INPUT LANDED IN
        # (the handle-resolved window), not the hit-test control chain.
        # window_root_identity(event.observed_target) reads the control
        # under the pointer, and during a window switch UIA can resolve a
        # chain from a window that does not exist yet (live REC-ccd6612:
        # Trusted List was created 16ms AFTER the click, yet its control
        # chain answered the hit test) — mixing that root with this
        # handle/title stamps a window combination that never existed and
        # misbinds the compiled selector's window identity. The snapshot
        # root for the SAME handle is same-source window evidence: when
        # known it wins; when unknown the root is omitted and the compiler
        # restores it from the instance's own snapshots (same-source by
        # construction).
        root = self._snapshot_root_for_handle(handle)
        if root:
            stamp["rootAutomationId"] = root
        # S1: the business event names its recorded instance, so downstream
        # correlation binds by instance rather than re-deriving one from raw
        # handles (review 0417). The native handle is the authoritative key
        # (review 0547): an input observation must VERIFY the trusted owner
        # even when the handle already maps to an instance (review 0627: a
        # pid change on the same HWND is forward identity evidence -- new
        # instance, identity_changed fact, manifest registration through the
        # SAME atomic declaration as every other entry). A handle NOT in the
        # index is a NEW observation (never aliased to a same-titled
        # sibling). Without a handle, attribution needs a UNAMBIGUOUS live
        # candidate: multiple same-title instances must stay an honest gap,
        # never "first wins".
        input_pid = window.get("pid")
        instance_id = (
            self._instance_by_handle.get(handle)
            if isinstance(handle, int)
            else None)
        if instance_id is not None and isinstance(handle, int):
            # Owner verification for an already-mapped handle.
            instance_id, identity_changed = self._instance_for_new_observation(
                handle=handle, title=title,
                process_name=stamp["processName"], pid=input_pid)
            if identity_changed:
                self._declare_instance_observation(
                    instance_id=instance_id, kind="identity_changed",
                    source="input_observation", handle=handle,
                    title=title, process_name=stamp["processName"],
                    pid=input_pid, origin="observed_during_flow",
                    monotonic_ms=event.monotonic_ms,
                    association="unknown",
                    ingress_sequence="auto")
        if instance_id is None and not isinstance(handle, int):
            # Candidates come from the MANIFEST (the declared instances),
            # filtered to live ones -- a retired instance's entry may still
            # be there, so liveness is decided by the authoritative handle
            # index (review 0547-3: a destroyed RI must not win).
            live_handles = set(self._instance_by_handle.values())
            candidates = {
                w.get("instanceId") for w in self.window_registry
                if w.get("instanceId")
                and str(w.get("processName") or "") == stamp["processName"]
                and w.get("title") == title}
            live = candidates & live_handles
            if len(live) == 1:
                instance_id = next(iter(live))
            elif len(live) > 1:
                instance_id = None  # ambiguous: honest gap, no RI stamp
        ambiguous_no_handle = (
            instance_id is None and not isinstance(handle, int)
            and title is not None and len({
                w.get("instanceId") for w in self.window_registry
                if w.get("instanceId")
                and str(w.get("processName") or "") == stamp["processName"]
                and w.get("title") == title}) > 0)
        if instance_id is None and not ambiguous_no_handle and (
                isinstance(handle, int) or title):
            # First observation of this window through the INPUT path (a
            # window the seed inventory missed or whose SHOW was lost). The
            # instance must be declared here -- uniformly across all first
            # observation entries: manifest entry + timeline fact + this
            # reference. The lifecycle BEFORE this observation was not seen,
            # so the source label says so honestly: input_observation, kind
            # observed, association unknown. Never "initial_inventory" (this
            # is not an inventory observation) and no invented created/opened
            # cause (review 0517 P1-3 -- numbering must not fabricate
            # lifecycle evidence).
            instance_id, _changed = self._instance_for_new_observation(
                handle=handle if isinstance(handle, int) else None,
                title=title, process_name=stamp["processName"],
                pid=input_pid)
            # Same atomic declaration as every other entry, carrying THIS
            # input observation's source and true receive sequence.
            self._declare_instance_observation(
                instance_id=instance_id, kind="observed",
                source="input_observation", handle=handle,
                title=title, process_name=stamp["processName"],
                pid=input_pid, origin="observed_during_flow",
                monotonic_ms=event.monotonic_ms,
                association="unknown",
                ingress_sequence="auto")
        if instance_id:
            stamp["instanceId"] = instance_id
        evidence["window"] = stamp
        return dataclasses.replace(event, evidence=evidence)

    def correlate(
        self,
        packet: HookPacket,
        scope: CaptureScope,
        sequence: int,
    ) -> RawCaptureEvent | tuple[RawCaptureEvent, ...] | None:
        from collections import deque as _dq
        if getattr(self, "packet_trace", None) is None:
            self.packet_trace = _dq(maxlen=40)
            self.scope_root_probe = {
                "scopeRoot": self._scope_root,
                "resolverPidBelongs": None,
            }
            try:
                _chk = getattr(self._resolver, "process_pid_belongs_to_root", None)
                if callable(_chk) and self._scope_root:
                    self.scope_root_probe["resolverPidBelongs"] = bool(
                        _chk(8040, self._scope_root))
            except Exception as _e:
                self.scope_root_probe["resolverPidBelongs"] = f"err:{_e}"
        self._rej_noted_this_call = False
        # True receive order for window-timeline facts: independent of the
        # raw output sequence (which only advances on produced events).
        self._ingress_counter += 1
        self._current_ingress = self._ingress_counter
        _pb = self._pending_press is not None
        _rej0 = len(self.rejections)
        _rec = self._lands_on_recorder_ui(packet)
        # 热路径归属查询**一次**:_window_for 是真实 OS 窗口查询
        # (window_at/foreground),trace 诊断与 inner 归属共享同一次
        # 结果 —— 诊断不再额外付出第二次查询(重复查询曾使每个按键
        # 的关联成本翻倍)。
        _wf = None
        if packet.kind != "window_transition":
            try:
                _wf = self._window_for(packet)
            except Exception:
                _wf = None
        _wfd = (f"win={_wf.get('processName')}/{_wf.get('pid')}/"
                f"h={_wf.get('handle')}/t={str(_wf.get('windowTitle'))[:24]}"
                if isinstance(_wf, dict) else f"win={_wf!r}"[:60])
        self._current_window_for = _wf
        _r = self._correlate_inner(packet, scope, sequence)
        try:
            _trace = getattr(self, "packet_trace", None)
            if _trace is not None:
                _exit = ("none" if _r is None else
                         f"tuple{len(_r)}" if isinstance(_r, tuple) else "event")
                _rej1 = len(self.rejections)
                _last = self.rejections[-1] if _rej1 > _rej0 else None
                _reason = (f"rej+{_rej1 - _rej0}:{_last.get('reason')}?"
                           if isinstance(_last, dict) else "rej+0")
                _pt = getattr(packet, 'screen_point', None)
                _trace.append(f"seq={sequence} kind={packet.kind} pt={_pt} "
                              f"{_wfd} recorderUI={_rec} pendingBefore={_pb} "
                              f"pendingAfter={self._pending_press is not None} "
                              f"exit={_exit} {_reason}")
        except Exception:
            pass
        return _r

    def _correlate_inner(self, packet, scope, sequence):
        if packet.kind == "window_transition":
            return self._window_transition(packet, scope, sequence)
        if self._lands_on_recorder_ui(packet):
            # The recorder UI is topmost, so this click was consumed by it and
            # the target application never saw it.  Recording it against the
            # target would put a step in the trace that never happened there —
            # a live HiSec capture did exactly that before this check existed.
            # A button callback fired just before these packets: the user
            # pressed Pause/Stop, so this is the recorder operating itself,
            # not the panel swallowing input aimed at the target (C08 — the
            # stop click is part of every recording; counting it as occlusion
            # flagged every honest capture with a false advisory).
            if self._is_recorder_control_click(packet):
                self.recorder_control_events += 1
                self._note_rejection("recorder_control", packet, None)
            else:
                self.recorder_ui_events += 1
                self._note_rejection("recorder_ui", packet, None)
            return None
        # Resolve the owning window once: this is a live window-server query
        # and doing it twice per packet doubled the correlation cost that the
        # worker pays for every keystroke.
        press_window = (
            (self._pending_press or {}).get("window")
            if packet.kind == "pointer_up" else None
        )
        # A click belongs to where it began. The receiving HWND can change its
        # title or content on mouse-down, before mouse-up reaches the queue;
        # classifying the release against that new state can drop an otherwise
        # valid click as out of scope.
        # 归属复用 correlate 顶层的一次查询结果(_current_window_for)——
        # 不再第二次打 OS 窗口查询。
        foreground = (
            press_window if isinstance(press_window, Mapping)
            else getattr(self, "_current_window_for", None)
        )
        if not isinstance(foreground, Mapping):
            foreground = self._window_for(packet)
        result = self._correlate(packet, scope, sequence, foreground)
        produced = (
            result if isinstance(result, tuple)
            else () if result is None else (result,)
        )
        if (not produced and not getattr(self, "_rej_noted_this_call", False)
                and packet.kind in {"pointer_up", "scroll"}):
            # In scope, not on the recorder, yet nothing came out. Without
            # this the step simply never appears and there is nothing to
            # explain why.
            self._note_rejection("no_event_produced", packet, foreground, scope=scope)
        stamped = tuple(self._with_window(event, foreground) for event in produced)
        if stamped:
            # The page as it stood around this step. Debounced by the
            # inventory, so a burst of typing costs one walk, not one each.
            fg_handle = foreground.get("handle")
            self._request_inventory(
                foreground,
                reason="step",
                monotonic_ms=stamped[0].monotonic_ms,
                instance_id=(self._instance_by_handle.get(fg_handle)
                             if isinstance(fg_handle, int) else None),
            )
        for event in stamped:
            if event.type in ACTION_EVENT_TYPES:
                self._last_action_causal_id = event.causal_id
                self._last_action_ms = event.monotonic_ms
                self._claim_windows_awaiting_cause(event)
        if not stamped:
            return None
        return stamped[0] if len(stamped) == 1 else stamped

    def _element_at(
        self,
        point: tuple[int, int],
        foreground: Mapping[str, object] | None,
    ) -> Mapping[str, object] | None:
        pid = (foreground or {}).get("pid")
        if pid is not None:
            try:
                return self._resolver.element_at(*point, int(pid))
            except TypeError:
                pass  # resolver predates the pid argument
            except Exception:
                return None
        return self._resolver.element_at(*point)

    def _stamped_window_gone(self, stamped: Mapping[str, object]) -> bool:
        """Is the hook-time stamped window no longer live?

        The closing-window race signature: the HWND was under the point at
        hook time but destroyed itself before the processing-time hit test
        (the desktop then answers UIA from_point). A LIVE stamped window
        with a foreign-owned element under the point is a genuine
        cross-application click and keeps the rejection path.
        """
        handle = stamped.get("handle")
        if not isinstance(handle, int) or isinstance(handle, bool):
            return False
        declared = None
        for window in self.window_registry:
            if window.get("handle") == handle:
                declared = window
                break
        if declared is not None and declared.get("closed"):
            return True
        probe = getattr(self._resolver, "native_window_is_alive", None)
        if callable(probe):
            try:
                # Unknown is not evidence of destruction.
                return probe(handle, stamped.get("pid")) is False
            except Exception:
                return False
        if declared is not None:
            return False
        # Never declared (no SHOW processed): the only hook-side fact is
        # that this exact HWND answered WindowFromPoint. A live-window
        # check via the resolver decides: unresolvable now = gone.
        from_native = getattr(self._resolver, "window_from_native", None)
        if callable(from_native):
            try:
                return from_native(stamped) is None
            except Exception:
                return True
        return True

    def _stamp_window_in_scope(self, stamped: Mapping[str, object],
                               scope: CaptureScope) -> bool:
        """Was the hook-time stamped window part of the recording's scope?

        The closing-window race veto trusts this stamp only when the window
        it names was itself in scope (process family + title regex): the
        hook pinned the true receiving HWND before the window destroyed
        itself. A stamp naming a foreign window is a genuine cross-app
        click and keeps the old rejection path.
        """
        process_name = stamped.get("processName")
        pid = stamped.get("pid")
        stamped_handle = stamped.get("handle")
        # A retired handle is no longer in the live index. Require the
        # original PID and title as well to reject unrelated handle reuse.
        if isinstance(stamped_handle, int) and not isinstance(stamped_handle, bool):
            for prior in reversed(self.window_registry):
                if prior.get("handle") == stamped_handle:
                    if prior.get("closed"):
                        return (isinstance(pid, int) and pid > 0 and prior.get("pid") == pid
                                and prior.get("title") == stamped.get("windowTitle")
                                and (not process_name or prior.get("processName") == process_name))
                    break
        if not isinstance(process_name, str) or not process_name:
            # A handle the correlator already indexed is in-scope by
            # construction (instances are only declared for scope windows).
            if isinstance(stamped_handle, int) \
                    and not isinstance(stamped_handle, bool) \
                    and stamped_handle in self._instance_by_handle:
                process_name = scope.process_name
        if not isinstance(process_name, str) or not process_name:
            # The hook stamps handle/pid/title only. Process membership is
            # judged through the resolver's own seams first (pid→root path
            # works on the target; psutil only as the local fallback).
            belongs = getattr(self._resolver,
                              "process_pid_belongs_to_root", None)
            if callable(belongs) and isinstance(pid, int) \
                    and not isinstance(pid, bool) and pid > 0 \
                    and self._scope_root:
                try:
                    if bool(belongs(pid, self._scope_root)):
                        process_name = scope.process_name
                except Exception:
                    process_name = None
            if not isinstance(process_name, str) or not process_name:
                if isinstance(pid, int) and not isinstance(pid, bool) \
                        and pid > 0:
                    try:
                        import psutil
                        process_name = psutil.Process(pid).name()
                    except Exception:
                        return False
                else:
                    return False
        # Scope membership, race-aware: a RETIRED instance (destroyed
        # window) was admitted while it lived — its recorded RI certifies
        # that. The live-admission mirror (_in_scope) covers still-alive
        # windows; the registry covers the ones the race killed (the
        # handle index is retired on destroy, the registry is history).
        handle = stamped.get("handle")
        if isinstance(handle, int) and not isinstance(handle, bool):
            for window in self.window_registry:
                if window.get("handle") == handle:
                    return True
        return self._in_scope({
            "processName": process_name,
            "windowTitle": str(stamped.get("windowTitle") or ""),
            "handle": handle,
            "pid": pid,
        }, scope)

    @staticmethod
    def _identifiable(target_data: Mapping[str, object] | None) -> bool:
        """Can a replay selector name this control at all?

        `controlType` alone cannot: a bare container type matches any number
        of elements. Only an automation id, an identifier or visible text
        distinguishes one control from its siblings.
        """
        if not target_data:
            return False
        return any(
            str(target_data.get(key) or "").strip()
            for key in ("automationId", "identifier", "text")
        )

    def _target_owned_by_scope(
        self,
        target_data: Mapping[str, object],
        foreground: Mapping[str, object] | None,
        scope: CaptureScope,
    ) -> bool:
        """Does the resolved element belong to the application being recorded?

        Production UIA must prove the element belongs to the input window's
        PID. Legacy resolver doubles without owner evidence retain their
        prior contract, but a missing/invalid production PID fails closed.
        """
        owner = target_data.get("ownerPid")
        if owner is None:
            # The production UIA resolver promises ownerPid. A missing value
            # means its ownership evidence failed, not that an arbitrary hit
            # test can be trusted. Keep older resolver doubles compatible.
            return not isinstance(self._resolver, WindowsUIAResolver)
        try:
            owner = int(owner)
        except (TypeError, ValueError):
            return not isinstance(self._resolver, WindowsUIAResolver)
        expected = (foreground or {}).get("pid")
        if expected is not None:
            try:
                if int(expected) == owner:
                    return True
            except (TypeError, ValueError):
                pass
        # A sibling process can own another window of this same product, but
        # it cannot own the control under this particular input window.
        return False

    def _note_rejection(
        self,
        reason: str,
        packet: HookPacket,
        window: Mapping[str, object] | None,
        *,
        scope: CaptureScope | None = None,
        owner_pid: object = None,
    ) -> None:
        # Input aimed at a *different* application is expected and enormous in
        # volume — ordinary typing elsewhere fills any buffer instantly and
        # buries the one rejection that explains a lost click. Only input that
        # resolved to this application's own windows is diagnostic.
        # F57/F62（审查钉死语义+审计报告修正）：identity 去重——id→weakref，
        # 命中须 ref() is packet 验证（防 ABA/地址复用吞账）；包销毁回调
        # 校验旧 ref 后移除（不阻 gc）；每实例独立（不跨 correlator 泄漏）。
        # 不用内容 hash（equal-but-distinct 包会被错误合并——审查指正）。
        seen = getattr(self, "_rej_seen", None)
        if seen is None:
            seen = self._rej_seen = {}
        key = id(packet)
        old_ref = seen.get(key)
        if old_ref is not None:
            if old_ref() is packet:
                return                      # 同一包对象：只计一次
            del seen[key]                   # 死 ref 或地址复用：换新记账
        def _on_dead(_r, _k=key, _s=seen):
            if _s.get(_k) is _r:
                del _s[_k]
        try:
            seen[key] = weakref.ref(packet, _on_dead)
        except Exception:
            pass                            # 不可弱引用类型：跳过去重不吞账
        if window is not None and scope is not None:
            if not self._process_in_scope(window.get("processName"), scope,
                                          window.get("pid")):
                self.foreign_app_events += 1
                return
        # F57/F64：双重记账由上方 id→weakref identity 去重承担；遗留
        # _last_rej_packet 裸 id 块已删（审查实测吞 distinct live packet）。
        if len(self.rejections) >= 60:
            self.rejections.pop(0)  # keep the most recent, not the first
        entry: dict[str, object] = {"reason": reason, "kind": packet.kind}
        if packet.screen_point is not None:
            entry["point"] = list(packet.screen_point)
        if window:
            entry["resolvedProcess"] = window.get("processName")
            entry["resolvedTitle"] = window.get("windowTitle")
            entry["resolvedHandle"] = window.get("handle")
        if owner_pid is not None:
            # The hit-test element's own owner, when known: the discriminator
            # between a sibling-process overlay and a UIA transient. Without
            # it a rejected click is unexplainable after the fact
            # (live REC-996dda21: two logo1-area clicks rejected, owner
            # forever unknown).
            entry["ownerPid"] = owner_pid
        self.rejections.append(entry)

    def _window_for(self, packet: HookPacket) -> Mapping[str, object]:
        """Which window this input belongs to.

        Pointer input carries its own answer: the window under the pointer.
        Using the *frontmost* window instead attributes a click to whatever
        happened to be in front, which in a live capture meant clicks inside
        the target were judged out of scope and dropped whenever another
        application was stacked above it.

        Keyboard input has no coordinate, so it genuinely belongs to the
        focused window and still resolves through `foreground()`.
        """
        # Prefer the window resolved while the input was happening. Deciding
        # it here instead re-reads a stacking order that has moved on, which
        # is how clicks admitted at the tap were judged to belong to another
        # application milliseconds later and lost.
        stamped = (packet.native or {}).get("window")
        if isinstance(stamped, Mapping) and stamped.get("processName"):
            return stamped
        if "window" in (packet.native or {}):
            enrich = getattr(self._resolver, "window_from_native", None)
            if callable(enrich):
                try:
                    return enrich(stamped) or {}
                except Exception:
                    return {}
            # macOS shares the correlator but its resolver has a different
            # native-window contract; retain its point lookup below.
        point = packet.screen_point
        locate = getattr(self._resolver, "window_at", None)
        if point is not None and callable(locate):
            try:
                located = locate(*point)
            except Exception:
                located = None
            if located:
                return located
            if getattr(self._resolver, "strict_point_ownership", False):
                # Production Windows hit testing is authoritative. macOS and
                # legacy resolvers retain their separate fallback contract.
                return {}
        return self._resolver.foreground()

    def _correlate(
        self,
        packet: HookPacket,
        scope: CaptureScope,
        sequence: int,
        foreground: Mapping[str, object] | None = None,
    ) -> RawCaptureEvent | tuple[RawCaptureEvent, ...] | None:
        if foreground is None:
            foreground = self._window_for(packet)
        if not self._in_scope(foreground, scope):
            # Late-processed click packets race a window's own destruction:
            # the click was queued (hook-time stamp names the dialog) before
            # the dialog closed, but the correlator runs after the destroy
            # retired the handle. The registry proves the handle WAS an
            # admitted scope window and the native stamp proves the packet
            # predates the close — admit it into the closing-window veto
            # path (observed=None → structured compile gap), never a silent
            # drop. A post-close hit-test that merely RESOLVES to the dead
            # window without the hook-time stamp keeps the rejection
            # (handle-eviction contract).
            stamped = (packet.native or {}).get("window")
            stamp_handle = (stamped or {}).get("handle")
            fg_handle = foreground.get("handle")
            declared_closed = False
            if isinstance(fg_handle, int) and not isinstance(fg_handle, bool):
                for window in self.window_registry:
                    if window.get("handle") == fg_handle:
                        declared_closed = bool(window.get("closed"))
                        break
            if not (declared_closed and isinstance(stamp_handle, int)
                    and stamp_handle == fg_handle):
                # Out-of-scope input is expected (the user may alt-tab), but
                # it must be countable so a short recording is never
                # mistaken for a complete one.
                self.out_of_scope_events += 1
                self._note_rejection("out_of_scope", packet, foreground, scope=scope)
                return None

        target_data = None
        if packet.screen_point is not None:
            # Hit test inside the admitted window's application, not against
            # whatever is on top of the screen.
            target_data = self._element_at(packet.screen_point, foreground)
            # A closing window destroys itself between the hook-time
            # WindowFromPoint and this processing-time UIA hit test: the
            # point then resolves the desktop BEHIND it (Explorer-owned),
            # and the click that closed the window is dropped as foreign —
            # live REC-e619605f lost the Log Center close-button step that
            # way (native stamp says Log Center; post-close hit test says
            # desktop pid 3456). When the hook-time stamp names the SAME
            # in-scope window the processing-time foreground resolved, the
            # element hit test must not override the stamp: admit the
            # click with the stamp's window identity and record the
            # observation honestly (no element tree → compile-time gap),
            # instead of silently dropping a real flow fact.
            stamped = (packet.native or {}).get("window")
            stamp_vetoed = False
            # The race-veto window identity prefers the PENDING PRESS's
            # recorded window (the mouse-DOWN moment — the last unambiguous
            # source-window fact) over the up packet's own stamp: by the
            # time the up is processed the window may already be destroyed
            # and the hook's WindowFromPoint answers the desktop instead.
            veto_stamp = stamped
            press = self._pending_press
            if packet.kind == "pointer_up" or (not isinstance(veto_stamp, Mapping)
                    or not isinstance(veto_stamp.get("handle"), int)):
                press_window = (press or {}).get("window") \
                    if isinstance(press, Mapping) else None
                if isinstance(press_window, Mapping) \
                        and isinstance(press_window.get("handle"), int):
                    veto_stamp = press_window
            if (target_data is not None
                    and not self._target_owned_by_scope(
                        target_data, foreground, scope)
                    and isinstance(veto_stamp, Mapping)
                    and isinstance(veto_stamp.get("handle"), int)
                    and self._stamp_window_in_scope(veto_stamp, scope)
                    and self._stamped_window_gone(veto_stamp)):
                # The stamped window was under the point at hook time and
                # is GONE now: the hit-test answered for whatever replaced
                # it (the desktop behind a closed dialog). The click
                # belongs to the dead window's flow — record it with
                # observed=None (compiler turns the missing identity into
                # a structured gap) instead of dropping it.
                target_data = None
                stamp_vetoed = True
        elif packet.kind == "key_command":
            focused = getattr(self._resolver, "focused", None)
            target_data = focused() if callable(focused) else None
        if target_data is not None and not self._target_owned_by_scope(
            target_data, foreground, scope,
        ):
            # Scope admission judges the window; the hit test judges raw
            # coordinates. When those disagree the recorder reads another
            # application's content — a live capture pulled a browser's web
            # area in this way. The recording must never carry it.
            # (A closing-window race is handled above: the hook-time stamp
            # vetoing the post-close hit test clears target_data first.)
            self.out_of_scope_events += 1
            self._note_rejection("target_outside_scope", packet, foreground, scope=scope,
                                 owner_pid=target_data.get("ownerPid"))
            return None
        observed = self._observed(target_data)
        if packet.kind == "pointer_up" and self._pending_press is not None:
            press_observed = self._pending_press.get("observed")
            if isinstance(press_observed, ObservedTarget):
                observed = press_observed

        if self._scroll_continues(packet):
            pending = self._pending_scroll
            pending["delta"] += packet.native.get("delta", 0)
            pending["notches"] = int(pending["notches"]) + 1
            pending["last_ms"] = packet.monotonic_ms
            pending["wall_time"] = packet.wall_time
            pending["pid"] = foreground.get("pid")
            return None

        # Any other input ends the gesture, and the gesture is recorded before
        # whatever ended it.  Nothing is persisted while the wheel is still
        # turning, so one flick is one step rather than one step per notch.
        pending_scroll = self._flush_scroll(scope, sequence)
        if pending_scroll is not None:
            sequence += 1

        if packet.kind == "pointer_down":
            self._pending_press = {
                "point": tuple(packet.screen_point or ()),
                "button": packet.button or "left",
                "monotonic_ms": packet.monotonic_ms,
                "observed": observed,
                # Mouse-down is the last unambiguous source-window moment.
                # The application may navigate or rename the same HWND before
                # mouse-up is delivered.
                "window": dict(foreground),
            }
            return pending_scroll

        if packet.kind == "text_activity":
            focused = getattr(self._resolver, "focused", None)
            focused_target = focused() if callable(focused) else None
            control_type = str(
                (focused_target or {}).get("controlType") or ""
            ).lower().removeprefix("ax")
            if any(tag in control_type for tag in ("edit", "document", "textfield", "textarea")):
                self._active_edit = focused_target
                self._edit_dirty = True
            return pending_scroll

        if packet.kind == "key_command":
            control_type = str(
                (target_data or {}).get("controlType") or ""
            ).lower().removeprefix("ax")
            command_modifiers = set(packet.modifiers).intersection({"CTRL", "ALT", "META"})
            is_edit = any(
                tag in control_type
                for tag in ("edit", "document", "textfield", "textarea")
            )
            if is_edit and (
                packet.key in {"SPACE", "BACKSPACE", "DELETE"}
                or (
                    packet.key in {"V", "X", "Y", "Z"}
                    and command_modifiers.intersection({"CTRL", "META"})
                )
            ):
                self._active_edit = target_data
                self._edit_dirty = True
                return pending_scroll
            if (
                packet.key == "SPACE"
                and control_type in {"checkbox", "radiobutton"}
                and (target_data or {}).get("toggleState") is not None
            ):
                toggled = RawCaptureEvent(
                    sequence=sequence,
                    wall_time=packet.wall_time,
                    monotonic_ms=packet.monotonic_ms,
                    type="toggle_change",
                    scope=scope,
                    input={"value": bool(target_data["toggleState"])},
                    observed_target=observed,
                    evidence={"foregroundPid": foreground.get("pid")},
                    causal_id="CAUSE-" + uuid.uuid4().hex,
                )
                return toggled if pending_scroll is None else (pending_scroll, toggled)
            if (
                packet.key in {"UP", "DOWN", "LEFT", "RIGHT", "HOME", "END"}
                and control_type in {"listitem", "menuitem", "treeitem", "tabitem"}
                and (target_data or {}).get("selected") is not None
            ):
                selected = RawCaptureEvent(
                    sequence=sequence,
                    wall_time=packet.wall_time,
                    monotonic_ms=packet.monotonic_ms,
                    type="selection_change",
                    scope=scope,
                    input={
                        "value": target_data.get("text"),
                        "selected": bool(target_data["selected"]),
                    },
                    observed_target=observed,
                    evidence={"foregroundPid": foreground.get("pid")},
                    causal_id="CAUSE-" + uuid.uuid4().hex,
                )
                return selected if pending_scroll is None else (pending_scroll, selected)

        pending_commit = None
        if self._active_edit is not None and (
            packet.kind == "pointer_up" or
            (packet.kind == "key_command" and packet.key in {"ENTER", "TAB"})
        ):
            pending_commit = self._text_commit(
                packet=packet,
                scope=scope,
                sequence=sequence,
                foreground=foreground,
            )
            if pending_commit is not None:
                sequence += 1
                if observed is None:
                    observed = pending_commit.observed_target

        if packet.kind == "pointer_up":
            press = self._pending_press
            self._pending_press = None
            drag = self._drag_input(press, packet, target_data)
            if drag is not None:
                event = RawCaptureEvent(
                    sequence=sequence,
                    wall_time=packet.wall_time,
                    monotonic_ms=packet.monotonic_ms,
                    type="drag_commit",
                    scope=scope,
                    input=drag,
                    observed_target=press["observed"],
                    evidence={"foregroundPid": foreground.get("pid")},
                    causal_id="CAUSE-" + uuid.uuid4().hex,
                )
                if isinstance((press or {}).get("window"), Mapping):
                    event = self._with_window(event, press["window"])
                ordered = tuple(
                    x for x in (pending_scroll, pending_commit, event) if x is not None
                )
                return ordered[0] if len(ordered) == 1 else ordered
            control_type = str(
                (target_data or {}).get("controlType") or ""
            ).lower().removeprefix("ax")
            is_primary_click = (packet.button or "left") == "left"
            if is_primary_click and control_type in {"checkbox", "radiobutton"} and (target_data or {}).get("toggleState") is not None:
                event_type = "toggle_change"
                event_input = {"value": bool(target_data["toggleState"])}
            elif is_primary_click and control_type in {"listitem", "menuitem", "treeitem", "tabitem"} and (target_data or {}).get("selected") is not None:
                event_type = "selection_change"
                event_input = {"value": target_data.get("text"), "selected": bool(target_data["selected"])}
            else:
                if not stamp_vetoed and not self._identifiable(target_data):
                    # The pointer landed on nothing the target application can
                    # name — no automation id, no identifier, no text. Such a
                    # step cannot be replayed as a click on anything: replay
                    # would click a coordinate and hit whatever happens to be
                    # there. It also makes selector synthesis ambiguous, which
                    # marks the whole recording incomplete. The user did not
                    # press a control, so this is not a step.
                    # (A stamp-vetoed packet is different: the click DID land
                    # in a scoped window at hook time; its tree died with the
                    # window. Dropping it would erase a real flow fact — the
                    # click is recorded with observed=None and the compiler
                    # turns the missing identity into a structured gap.)
                    self.unidentified_target_events += 1
                    self._note_rejection(
                        "target_not_identifiable", packet, foreground, scope=scope,
                    )
                    return pending_scroll
                event_type = "pointer_click"
                event_input = {
                    "button": packet.button or "left",
                    "clickCount": 1,
                    "screenPoint": list(packet.screen_point or ()),
                }
            if control_type in {"edit", "document"}:
                self._active_edit = target_data
                self._edit_dirty = False
        elif packet.kind == "scroll":
            delta = packet.native.get("delta", 0)
            if not isinstance(delta, (int, float)) or isinstance(delta, bool) or delta == 0:
                return pending_scroll
            self._pending_scroll = {
                "delta": delta,
                "notches": 1,
                "sign": 1 if delta > 0 else -1,
                "point": tuple(packet.screen_point or ()),
                "last_ms": packet.monotonic_ms,
                "wall_time": packet.wall_time,
                "observed": observed,
                "pid": foreground.get("pid"),
                "causal_id": "CAUSE-" + uuid.uuid4().hex,
            }
            return pending_scroll
        elif packet.kind == "key_command":
            event_type = "key_command"
            event_input = {"key": packet.key, "modifiers": list(packet.modifiers)}
        else:
            return pending_scroll
        def _emit(*produced):
            ordered = tuple(x for x in produced if x is not None)
            return ordered[0] if len(ordered) == 1 else (ordered or None)

        evidence = {"foregroundPid": foreground.get("pid")}
        if event_type == "pointer_click":
            evidence["doubleClickIntervalMs"] = self._double_click_ms
        event = RawCaptureEvent(
            sequence=sequence,
            wall_time=packet.wall_time,
            monotonic_ms=packet.monotonic_ms,
            type=event_type,
            scope=scope,
            input=event_input,
            observed_target=observed,
            evidence=evidence,
            causal_id=self._causal_id(event_type, packet, observed),
        )
        if packet.kind == "pointer_up" and isinstance((press or {}).get("window"), Mapping):
            event = self._with_window(event, press["window"])
        return _emit(pending_scroll, pending_commit, event)


class WindowsWinEventDriver:
    """Subscribe to top-level window show/destroy events for one process.

    ``EVENT_OBJECT_DESTROY`` arrives when the window is already gone, so titles
    seen at show time are remembered and replayed into the close packet.  The
    callback stays inside the same bounded-emit rule as the input hooks.
    """

    EVENT_OBJECT_DESTROY = 0x8001
    EVENT_OBJECT_SHOW = 0x8002
    EVENT_OBJECT_HIDE = 0x8003
    OBJID_WINDOW = 0
    GA_ROOT = 2
    GA_ROOTOWNER = 3
    WINEVENT_OUTOFCONTEXT = 0x0000
    WINEVENT_SKIPOWNPROCESS = 0x0002
    WM_QUIT = 0x0012

    def __init__(self, process_name: str, application_root: str | None = None) -> None:
        self.process_name = process_name
        self.application_root = ntpath.normcase(application_root.rstrip("\\/")) if application_root else None
        self._emit: Callable[[HookPacket], None] | None = None
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self._startup_error: Exception | None = None
        self._hook = None
        self._callback = None
        self._titles: dict[int, tuple[str, str, int]] = {}
        # S1: window events this hook could not attribute (e.g. a DESTROY for
        # a window whose SHOW this hook never observed). Counted here so the
        # final coverage block declares the loss instead of claiming
        # continuity; drained by the session via the capture source.
        self.dropped_window_events = 0
        # 无 SHOW 期记录的 DESTROY(环境噪音判读明细,0002 口径):
        # 同时计入 dropped_window_events(总流失,0517 原语义)并在本
        # 明细计数,经 source 吸收读流向最终 coverage,供消费者区分
        # 环境噪音与目标流失。
        self.unattributed_destroy_events = 0

    @staticmethod
    def _matches(actual: object, expected: str) -> bool:
        return str(actual or "").lower().removesuffix(".exe") == expected.lower().removesuffix(".exe")

    def _run(self) -> None:  # pragma: no cover - exercised on Windows acceptance target
        try:
            if sys.platform != "win32":
                raise RecordingModelError(
                    "recording_capture_unavailable",
                    "Windows window-event hooks require win32",
                    path="scope.backend",
                )
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)

            proc = ctypes.WINFUNCTYPE(
                None, ctypes.c_void_p, wintypes.DWORD, wintypes.HWND,
                wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD,
            )
            user32.SetWinEventHook.argtypes = [
                wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, proc,
                wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            ]
            user32.SetWinEventHook.restype = ctypes.c_void_p
            user32.UnhookWinEvent.argtypes = [ctypes.c_void_p]

            def process_name_of(pid: int) -> str:
                handle = kernel32.OpenProcess(0x0400 | 0x0010, False, pid)
                if not handle:
                    return ""
                try:
                    buffer = ctypes.create_unicode_buffer(260)
                    if psapi.GetModuleBaseNameW(handle, None, buffer, 260):
                        return buffer.value
                    return ""
                finally:
                    kernel32.CloseHandle(handle)

            def window_title(hwnd) -> str:
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return ""
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                return buffer.value

            def belongs_to_application(pid: int, name: str) -> bool:
                if self.application_root:
                    try:
                        import psutil
                        executable = psutil.Process(pid).exe()
                        return _executable_in_root(executable, self.application_root)
                    except Exception:
                        return False
                return self._matches(name, self.process_name)

            def callback(hook, event, hwnd, id_object, id_child, thread_id, timestamp):
                del hook, thread_id, timestamp
                if self._emit is None or not hwnd:
                    return
                if id_object != self.OBJID_WINDOW or id_child != 0:
                    return
                handle = int(hwnd)
                if event == self.EVENT_OBJECT_DESTROY:
                    # DESTROY is checked BEFORE the ancestor probe: the
                    # window is already gone, so GetAncestor may return 0 and
                    # querying it here would swallow every destroy fact.
                    # Identity comes from the remembered SHOW-time record --
                    # never from re-querying the dead HWND.
                    remembered = self._titles.pop(handle, None)
                    if remembered is None:
                        # 无 SHOW 期记录的 DESTROY(0517 契约):计入丢包
                        # 总数(保持 dropped_window_events 原语义),
                        # unattributed_destroy_events 是其明细(0002 口径),
                        # 经 source 吸收读流向最终 coverage,供区分环境
                        # 噪音与目标流失。
                        self.dropped_window_events += 1
                        self.unattributed_destroy_events += 1
                        return
                    title, name, resolved_pid = remembered
                    self._emit(HookPacket(
                        kind="window_transition",
                        monotonic_ms=int(time.monotonic() * 1000),
                        wall_time=_utc_now(),
                        native={
                            "kind": "closed",
                            "nativeKind": "destroyed",
                            "processName": name,
                            "title": title,
                            "pid": resolved_pid,
                            "handle": handle,
                        },
                    ))
                    return
                if user32.GetAncestor(hwnd, self.GA_ROOT) != hwnd:
                    return
                # Design 11 D2: the OWNER edge is recorded window evidence,
                # not a merge key. A top-level menu/submenu carries its own
                # HWND and title (EDRClient submenus inherit the owner's
                # title), so same-titled coexisting windows are only
                # distinguishable by this native relation — captured at the
                # hook where it is authoritative, carried through the packet,
                # and resolved to an owner INSTANCE only against the live
                # instance index (never by title).
                owner_hwnd = user32.GetAncestor(hwnd, self.GA_ROOTOWNER)
                if event == self.EVENT_OBJECT_SHOW:
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    name = process_name_of(int(pid.value))
                    if not belongs_to_application(int(pid.value), name):
                        return
                    title = window_title(hwnd)
                    self._titles[handle] = (title, name, int(pid.value))
                    kind, resolved_pid = "opened", int(pid.value)
                    native_kind = "shown"
                else:
                    # HIDE: keep the identity -- a hidden window can be shown
                    # again, and popping here would lose the record a later
                    # DESTROY needs.
                    remembered = self._titles.get(handle)
                    if remembered is None:
                        return
                    title, name, resolved_pid = remembered
                    kind = "closed"
                    native_kind = "hidden"
                native = {
                    "kind": kind,
                    "nativeKind": native_kind,
                    "processName": name,
                    "title": title,
                    "pid": resolved_pid,
                    "handle": handle,
                }
                if owner_hwnd and owner_hwnd != hwnd:
                    native["ownerHandle"] = int(owner_hwnd)
                self._emit(HookPacket(
                    kind="window_transition",
                    monotonic_ms=int(time.monotonic() * 1000),
                    wall_time=_utc_now(),
                    native=native,
                ))

            self._callback = proc(callback)
            self._hook = user32.SetWinEventHook(
                self.EVENT_OBJECT_DESTROY, self.EVENT_OBJECT_HIDE,
                None, self._callback, 0, 0,
                self.WINEVENT_OUTOFCONTEXT | self.WINEVENT_SKIPOWNPROCESS,
            )
            if not self._hook:
                raise RecordingModelError(
                    "recording_permission_missing", "SetWinEventHook failed"
                )
            self._thread_id = kernel32.GetCurrentThreadId()
            self._ready.set()
            message = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        except Exception as exc:
            self._startup_error = exc
            self._ready.set()
        finally:
            if self._hook:
                try:
                    ctypes.WinDLL("user32", use_last_error=True).UnhookWinEvent(self._hook)
                except Exception:
                    pass
                self._hook = None

    def start(self, emit: Callable[[HookPacket], None]) -> None:
        self._emit = emit
        self._ready.clear()
        self._startup_error = None
        self._titles.clear()
        self._thread = threading.Thread(
            target=self._run, name="edr-ga-recording-window-events", daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(timeout=5):
            raise RecordingModelError(
                "recording_permission_missing", "window-event hook startup timed out"
            )
        if self._startup_error is not None:
            raise self._startup_error

    def stop(self) -> None:
        if self._thread_id is not None and sys.platform == "win32":  # pragma: no cover
            ctypes.WinDLL("user32", use_last_error=True).PostThreadMessageW(
                self._thread_id, self.WM_QUIT, 0, 0
            )
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        self._thread = None
        self._thread_id = None


def windows_source_factory(backend: object | None = None):
    """Build the Windows capture source, optionally bound to the backend."""

    def create(scope: CaptureScope, sink: Callable[[RawCaptureEvent], bool]):
        if sys.platform != "win32":
            raise RecordingModelError(
                "recording_capture_unavailable",
                "windows_pywinauto recording requires a Windows target",
                path="scope.backend",
            )
        resolver = WindowsUIAResolver(backend)
        inventory = ControlInventory(resolver)
        return QueuedCaptureSource(
            scope=scope,
            sink=sink,
            driver=CompositeHookDriver(
                WindowsLowLevelHookDriver(),
                WindowsWinEventDriver(scope.process_name,
                                      application_root=resolver.application_root(scope.process_name)),
            ),
            correlator=WindowsUIACorrelator(resolver, inventory=inventory),
            inventory=inventory,
        )

    return create
