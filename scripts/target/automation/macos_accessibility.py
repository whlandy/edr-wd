"""
macos_accessibility.py — macOS automation backend (v1 minimal).

Drives the macOS GUI via shell tools that ship with macOS:

  - screencapture  — full screen capture
  - osascript      — AppleScript bridge (System Events for app/window enumeration)
  - system_profiler — JSON metadata for app bundle ids
  - swift/CoreGraphics — fallback window enumeration for Qt/HiSec windows
  - cliclick       — optional, for click_at() if available
  - python ctypes  — Quartz.CGEvent for click_at() when cliclick is not present

This backend exposes a conservative macOS Accessibility tree through System
Events. It is not as rich as Windows UIA, but it supports `dump_tree()` and
selector-based `click()` for common controls by role/name/description/value
plus coordinate fallback.

It does expose a cross-platform action-space subset (`click_at`,
`double_click_at`, `right_click_at`, `middle_click_at`, `hover_at`, `drag`,
`scroll`) so the agent can still perform component-scoped fallback gestures on
macOS when semantic selectors are unavailable.

Permission requirements (set up once on the target Mac):
  - System Settings → Privacy & Security → Accessibility
       (Terminal / Python / osascript — depending on which process the
        MCP server runs as)
  - System Settings → Privacy & Security → Screen Recording
       (for screencapture to capture the actual screen content
        instead of a black image)

Without these, screenshot() may return a black PNG, and osascript calls
that drive System Events will fail with "Not authorized".
"""

from __future__ import annotations

import json
import base64
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Optional, Any
from collections.abc import Mapping

import pyautogui

from .base import lock_criteria_mismatch, release_window_lock_if_window_changed
from .macos_capture import capture_png

try:
    from artifacts import screenshot_path
except ImportError:
    from target.artifacts import screenshot_path


# ── Helpers ───────────────────────────────────────────────────────────────────

def _run(cmd: list[str], timeout: float = 10.0) -> tuple[int, str]:
    """Run a subprocess, return (rc, combined_output). Never raises."""
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return cp.returncode, (cp.stdout or "") + (cp.stderr or "")
    except subprocess.TimeoutExpired:
        return -1, f"timeout after {timeout}s"
    except FileNotFoundError as e:
        return -1, f"command not found: {e}"


def _applescript_string(value: str) -> str:
    """Quote a Python string as an AppleScript string literal.

    `json.dumps` looks close enough — it escapes `"` and `\\` exactly the way
    AppleScript does — but it also escapes every non-ASCII character as
    `\\uXXXX`, which AppleScript does not understand: it yields the literal
    characters `u5b89` rather than the intended one. On a Chinese-language
    product that breaks every application and window name, so the escaping has
    to be written for AppleScript rather than borrowed from JSON.
    """
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _run_osascript(script: str, timeout: float = 10.0) -> tuple[int, str]:
    """Run an osascript -e invocation."""
    return _run(["osascript", "-e", script], timeout=timeout)


def _parse_system_events_window_triple(out: str, app_name: str) -> list[dict]:
    """解析单进程窗口查询的扁平输出为标准窗口条目。

    AppleScript 把 {names, positions, sizes, pidStr} 展平成逗号分隔序列：
    "标题, x, y, w, h, pid"（每窗口 5 个字段，标题可能含逗号——从尾部固定
    偏移反解 x/y/w/h 与 pid，其余为标题）。逐窗口组装，与完整枚举的条目
    形状保持一致。
    """
    fields = [f.strip().strip('"') for f in out.split(",") if f.strip() != ""]
    if len(fields) < 5:
        return []
    try:
        owner_pid = int(fields[-1])
    except ValueError:
        return []
    body = fields[:-1]
    # 标题可能自身含逗号：从尾部取 4 个数字（x, y, w, h），其余为标题
    nums: list[int] = []
    cut = len(body)
    while cut > 0 and len(nums) < 4:
        cut -= 1
        try:
            nums.insert(0, int(body[cut]))
        except ValueError:
            break
    if len(nums) < 4:
        return []
    titles = [", ".join(body[:cut])]
    x, y, w, h = nums

    windows = []
    for title in titles:
        rect = {"x": x, "y": y, "w": w, "h": h}
        windows.append({
            "app_name": app_name,
            "bundle_id": None,
            "window_title": str(title or ""),
            "pid": None,
            "title": str(title or ""),
            "class_name": app_name,
            "processName": app_name,
            "process_name": app_name,
            "handle": None,
            "process_id": owner_pid,
            "rectangle": rect,
            "visible": w > 0 and h > 0,
            "enabled": True,
        })
    return windows


def _allow_real_mouse_actions() -> bool:
    return os.environ.get("EDR_WD_ALLOW_REAL_CLICKS", "0") == "1"


# ── _MacOSConnectedApp: pywinauto-like interface for restore_edr ─────────────

class _MacOSConnectedApp:
    """
    Provides the minimal pywinauto-like interface that restore_edr (server.py)
    expects: .windows(), .is_minimized(), .restore(), .wait_for_not_minimized().
    Uses live window enumeration — no pywinauto dependency.
    """

    def __init__(self, backend: "MacOSAccessibilityBackend"):
        self._backend = backend

    def _cg_windows_for_app(self) -> list[dict]:
        """Return currently enumerated windows, never the cached connection."""
        pid = getattr(self._backend, "_connected_pid", None)
        if pid is None:
            return []
        listed = self._backend.list_windows()
        windows = (listed.get("windows", ()) if listed.get("ok")
                   else self._backend._list_windows_cg())
        return [
            {**window, "title": window.get("window_title") or window.get("title") or ""}
            for window in windows if window.get("pid") == pid
        ]

    def windows(self) -> list:
        """Return list of proxy window objects (minimal interface)."""
        snapshot = getattr(self._backend, "_connected_window_snapshot", None) or {}
        handle = snapshot.get("handle")
        return [_MacOSWindowProxy(w, self._backend) for w in self._cg_windows_for_app()
                if w.get("rectangle") and (handle is None or w.get("handle") == handle)]

    def is_minimized(self) -> bool:
        """Best-effort: check if all app windows have y >= 1 (screen visible)."""
        wins = self._cg_windows_for_app()
        return len(wins) == 0  # If no windows visible, consider not minimized (stub)

    def restore(self) -> None:
        """macOS: no-op. CGWindowList cannot change window state."""
        pass

    def wait_for_not_minimized(self, timeout: float = 5.0) -> None:
        """Stub: CGWindowList cannot change window state; always return immediately."""
        pass

    def wait_for_minimized(self, timeout: float = 0.5) -> None:
        """Stub."""
        pass


class _MacOSWindowProxy:
    """Minimal window proxy returned by _MacOSConnectedApp.windows()."""

    def __init__(self, win_info: dict, backend: "MacOSAccessibilityBackend"):
        self._win_info = win_info
        self._backend = backend

    @property
    def rectangle(self):
        bounds = self._win_info.get("rectangle")
        if (not isinstance(bounds, dict) or int(bounds.get("w") or 0) <= 0
                or int(bounds.get("h") or 0) <= 0):
            raise ValueError("window_rectangle_unavailable")
        class _Rect:
            def __init__(self, rect):
                self.left = int(rect["x"])
                self.top = int(rect["y"])
                self._w = int(rect["w"])
                self._h = int(rect["h"])
            def width(self): return self._w
            def height(self): return self._h
        return _Rect(bounds)

    def is_minimized(self) -> bool:
        return False

    def restore(self) -> None:
        pass

    def wait_for_not_minimized(self, timeout: float = 5.0) -> None:
        pass

    def wait_for_minimized(self, timeout: float = 0.5) -> None:
        pass


# ── Backend ───────────────────────────────────────────────────────────────────

class MacOSAccessibilityBackend:
    """AutomationBackend implementation for macOS targets."""

    _connected_window_snapshot: Optional[dict] = None

    @property
    def backend(self) -> str:
        return "macos_accessibility"

    # ── Window lock ──────────────────────────────────────────────────────────

    def _frontmost_window_state(self) -> dict:
        script = (
            'tell application "System Events"\n'
            '  set frontProc to first process whose frontmost is true\n'
            '  set procName to name of frontProc\n'
            '  set pidStr to unix id of frontProc as string\n'
            '  set winName to ""\n'
            '  try\n'
            '    if exists window 1 of frontProc then set winName to name of window 1 of frontProc\n'
            '  end try\n'
            '  return procName & "\\t" & pidStr & "\\t" & winName\n'
            'end tell\n'
        )
        rc, out = _run_osascript(script, timeout=5)
        if rc != 0:
            return {"ok": False, "error": f"frontmost window query failed (rc={rc}): {out.strip()}"}
        parts = out.strip().split("\t")
        pid = None
        if len(parts) > 1:
            try:
                pid = int(parts[1])
            except ValueError:
                pass
        state = {
            "ok": True,
            "process_name": parts[0] if parts else "",
            "pid": pid,
            "title": parts[2] if len(parts) > 2 else "",
        }
        lock = getattr(self, "_window_lock", None)
        if isinstance(lock, dict) and lock.get("handle") is not None:
            # System Events may expose an empty title even for a foreground
            # window with a CG title. CG z-order provides the frontmost native
            # window of this process; its ID, not a title, must satisfy the
            # exact lock. A sibling stacked above the target fails closed.
            for window in self._cg_window_zorder():
                rect = window.get("rect") or ()
                if (window.get("pid") == state["pid"]
                        and len(rect) == 4 and rect[2] > 0 and rect[3] > 0):
                    state["handle"] = window.get("number")
                    if not state["title"]:
                        state["title"] = window.get("title") or ""
                    break
        if isinstance(lock, dict) and not self._state_matches_lock(state, lock):
            # System Events' "frontmost process" tracks which app owns the
            # menu bar/Dock focus. A tray-style agent (LSUIElement /
            # background-only) never owns that, no matter how visible its
            # window is or how it was raised — so a lock on one of these
            # windows can never be verified this way. Fall back to asking
            # whether the locked window is unoccluded in the actual
            # on-screen stacking order instead of demanding an app-level
            # transition that this class of process cannot make.
            fallback = self._locked_window_visible_state(lock)
            if fallback is not None:
                return fallback
        return state

    def _is_background_only(self, process_name: str) -> bool:
        """True if System Events reports this process as background-only.

        A background-only (tray/agent-style) process has no Dock icon and
        never becomes "frontmost" in System Events' sense, regardless of
        window visibility.
        """
        script = (
            'tell application "System Events" to get background only '
            f'of process "{process_name}"'
        )
        rc, out = _run_osascript(script, timeout=3)
        return rc == 0 and out.strip().lower() == "true"

    def _cg_window_zorder(self) -> list[dict]:
        """On-screen windows via CGWindowList, front-to-back as CG reports them."""
        try:
            import Quartz
        except Exception:
            return []
        try:
            listing = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly
                | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID,
            )
        except Exception:
            return []
        windows = []
        for item in listing or []:
            bounds = item.get("kCGWindowBounds") or {}
            windows.append({
                "pid": item.get("kCGWindowOwnerPID"),
                "title": str(item.get("kCGWindowName") or ""),
                "number": item.get("kCGWindowNumber"),
                "rect": (
                    float(bounds.get("X", 0)), float(bounds.get("Y", 0)),
                    float(bounds.get("Width", 0)), float(bounds.get("Height", 0)),
                ),
            })
        return windows

    def _desktop_chrome_pids(self) -> set[int]:
        """PIDs of desktop-chrome processes with a non-occluding full-screen
        CGWindowList entry (see `_locked_window_visible_state`)."""
        try:
            from AppKit import NSRunningApplication
        except Exception:
            return set()
        pids: set[int] = set()
        for bundle_id in ("com.apple.dock", "com.apple.loginwindow"):
            try:
                apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id)
            except Exception:
                continue
            for app in apps or []:
                try:
                    pids.add(int(app.processIdentifier()))
                except Exception:
                    continue
        return pids

    def _locked_window_visible_state(self, lock: dict) -> Optional[dict]:
        """Verify a background-only process's lock by on-screen z-order.

        Returns a state dict matching `_frontmost_window_state()`'s shape
        when the locked window is on screen and nothing from a *different*
        process is drawn in front of it; None when the process is not
        background-only (the caller should not use this fallback) or the
        window cannot be confirmed unoccluded.
        """
        process_name = lock.get("process_name")
        if not process_name or not self._is_background_only(str(process_name)):
            return None
        zorder = self._cg_window_zorder()
        lock_pid = lock.get("pid")
        snapshot = lock.get("snapshot") if isinstance(lock.get("snapshot"), dict) else {}
        title = str(snapshot.get("title") or "")
        handle = lock.get("handle")
        target = None
        target_index = None
        for index, window in enumerate(zorder):
            if handle is not None and window.get("number") != handle:
                continue
            if lock_pid is not None and window["pid"] != lock_pid:
                continue
            if title and window["title"] and window["title"] != title:
                continue
            target = window
            target_index = index
            break
        if target is None:
            # Not currently on screen at all; never fabricate a match.
            return None
        chrome_pids = self._desktop_chrome_pids()
        tx, ty, tw, th = target["rect"]
        for window in zorder[:target_index]:
            if window["pid"] == target["pid"]:
                if handle is not None:
                    ox, oy, ow, oh = window["rect"]
                    if ox < tx + tw and ox + ow > tx and oy < ty + th and oy + oh > ty:
                        return None
                continue  # another window of the same app stacked in front
            if window["pid"] in chrome_pids:
                # Dock registers a desktop-spanning CGWindowList entry for
                # its own Spaces/Exposé hit-testing that is not actually
                # painted over app content — discovered live: it made a
                # fully visible HiSec window read as occluded end to end.
                continue
            ox, oy, ow, oh = window["rect"]
            if ox < tx + tw and ox + ow > tx and oy < ty + th and oy + oh > ty:
                return None  # covered by a different, genuinely frontmost window
        return {
            "ok": True,
            "process_name": str(process_name),
            "pid": target["pid"],
            "title": target["title"],
            "handle": target["number"],
            "matched_by": "cg_zorder_unoccluded",
        }

    def _connected_window_state(self) -> dict:
        snapshot = getattr(self, "_connected_window_snapshot", None)
        if isinstance(snapshot, dict):
            return {
                "ok": True,
                "process_name": snapshot.get("owner") or getattr(self, "_connected_app", None),
                "pid": snapshot.get("pid") or getattr(self, "_connected_pid", None),
                "title": snapshot.get("title") or snapshot.get("window_title") or "",
                "rectangle": snapshot.get("rectangle"),
                "handle": snapshot.get("handle"),
            }
        app_name = getattr(self, "_connected_app", None)
        pid = getattr(self, "_connected_pid", None)
        if app_name or pid:
            return {"ok": True, "process_name": app_name, "pid": pid, "title": ""}
        return {"ok": False, "error": "Not connected"}

    def _refresh_connected_window_rectangle(self) -> bool:
        """Resolve one real CoreGraphics window rectangle for screenshot scope."""
        snapshot = getattr(self, "_connected_window_snapshot", None)
        if not isinstance(snapshot, dict):
            return False
        snapshot["rectangle_verified"] = False
        pid = snapshot.get("pid") or getattr(self, "_connected_pid", None)
        owner = str(snapshot.get("owner") or getattr(self, "_connected_app", None) or "").lower()
        title = str(snapshot.get("title") or "")
        handle = snapshot.get("handle")
        candidates = []
        for window in self._list_windows_cg():
            if handle is not None and window.get("handle") != handle:
                continue
            rectangle = window.get("rectangle")
            if not isinstance(rectangle, dict):
                continue
            if int(rectangle.get("w") or 0) <= 0 or int(rectangle.get("h") or 0) <= 0:
                continue
            if pid is not None and window.get("pid") != pid:
                continue
            if pid is None and owner:
                actual_owner = str(window.get("app_name") or "").lower()
                if owner not in actual_owner and actual_owner not in owner:
                    continue
            candidates.append(window)
        if title:
            titled = [
                window for window in candidates
                if str(window.get("window_title") or "") == title
            ]
            if titled:
                candidates = titled
        if len(candidates) != 1:
            return False
        selected = candidates[0]
        snapshot["rectangle"] = dict(selected["rectangle"])
        snapshot["handle"] = selected.get("handle")
        snapshot["rectangle_verified"] = True
        return True

    def _state_matches_lock(self, state: dict, lock: dict) -> bool:
        if not state.get("ok"):
            return False
        if lock.get("pid") is not None:
            if state.get("pid") != lock.get("pid"):
                return False
        elif lock.get("process_name"):
            current = (state.get("process_name") or "").lower()
            expected = str(lock["process_name"]).lower()
            if expected not in current and current not in expected:
                return False
        if lock.get("title_re"):
            try:
                if not re.search(str(lock["title_re"]), state.get("title") or ""):
                    return False
            except re.error:
                return False
        # A lock that captured no native handle (e.g. a minimized window, which
        # CGWindowList omits) cannot prove it still owns any particular window.
        # pid+title alone would let it verify against a window the lock never
        # observed, so refuse it rather than degrade to geometry-free matching.
        if lock.get("handle") is None:
            return False
        if state.get("handle") != lock["handle"]:
            return False
        return True

    def _activate_locked_window(self) -> dict:
        lock = getattr(self, "_window_lock", None)
        if not isinstance(lock, dict):
            return {"ok": False, "error": "No window lock"}
        app_name = lock.get("process_name")
        if not app_name:
            return {"ok": False, "error": "Window lock has no process_name"}
        result = self.activate_app(app_name=str(app_name))
        # `restored` from activate_app speaks for the *process*: any owned
        # window on-screen satisfies it.  When this activation is for a lock,
        # the caller asked a narrower question — did the locked window itself
        # come back?  With several windows of one process (EDRClient's main
        # window vs. its log center) a sibling being visible must not answer
        # yes.  Keep the lock's own answer, and the app-level one, side by side.
        # Only worth the extra enumeration when the app-level answer was yes.
        if result.get("restored"):
            onscreen = [
                window for window in self.list_windows().get("windows", ())
                if window.get("pid") == lock.get("pid")
                and window.get("handle") is not None
                and isinstance(window.get("rectangle"), Mapping)
                and self._state_matches_lock(
                    {"ok": True, "pid": window.get("pid"),
                     "title": window.get("window_title"),
                     "process_name": window.get("app_name"),
                     "handle": window.get("handle")},
                    lock,
                )
            ]
            result["locked_window_restored"] = bool(onscreen)
            if not onscreen:
                result["restored"] = False
                result["code"] = "activation_no_locked_window"
                result["error"] = (
                    "the application was brought forward but the locked window "
                    "itself is still not on-screen"
                )
        return result

    def lock_window(
        self,
        title_re: Optional[str] = None,
        process_name: Optional[str] = None,
        pid: Optional[int] = None,
        strict: bool = True,
        activate: bool = True,
    ) -> dict:
        self._refresh_connected_window_rectangle()
        state = self._connected_window_state()
        if not state.get("ok"):
            state = self._frontmost_window_state()
        if not state.get("ok"):
            return state
        mismatch = lock_criteria_mismatch(state, title_re, process_name, pid)
        if mismatch:
            return {
                "ok": False,
                "code": "window_lock_criteria_mismatch",
                "error": (
                    "the connected window does not match the requested lock "
                    "criteria; connect the intended window first"
                ),
                "mismatch": mismatch,
                "requested": {
                    "title_re": title_re,
                    "process_name": process_name,
                    "pid": pid,
                },
                "actual": {
                    "title": state.get("title"),
                    "process_name": state.get("process_name"),
                    "pid": state.get("pid"),
                },
            }
        # Identity always describes the window actually locked; caller
        # arguments only fill gaps the live observation could not supply.
        lock = {
            "backend": self.backend,
            "title_re": title_re or (re.escape(state.get("title") or "") if state.get("title") else None),
            "process_name": state.get("process_name") or process_name,
            "pid": state.get("pid") if state.get("pid") is not None else pid,
            "handle": state.get("handle"),
            "strict": bool(strict),
            "snapshot": state,
        }
        self._window_lock = lock
        if activate:
            self._activate_locked_window()
        verify = self.verify_window_lock(activate=activate)
        if verify.get("ok") is not True:
            # A refused verification means this lock was never confirmed by
            # the caller; keeping it in backend state would let
            # get_window_lock report an unverified lock and could resurrect
            # it on a later verify once the foreground happens to match.
            # The attempted identity stays in the response for diagnosis.
            self._window_lock = None
            return {"ok": False, "locked": False, "code": verify.get("code"),
                    "error": verify.get("error"), "lock": lock, "verify": verify}
        return {"ok": True, "lock": lock, "verify": verify}

    def unlock_window(self) -> dict:
        previous = getattr(self, "_window_lock", None)
        self._window_lock = None
        return {"ok": True, "previous": previous}

    def get_window_lock(self) -> dict:
        lock = getattr(self, "_window_lock", None)
        return {"ok": True, "locked": lock is not None, "lock": lock}

    def verify_window_lock(self, activate: bool = True) -> dict:
        result = self._evaluate_window_lock(activate=activate)
        if result.get("locked") and result.get("ok"):
            lock = self._window_lock
            snapshot = getattr(self, "_connected_window_snapshot", None)
            if (isinstance(snapshot, dict) and lock.get("handle") is not None
                    and snapshot.get("handle") == lock["handle"]
                    and snapshot.get("pid") == lock.get("pid")):
                if self._refresh_connected_window_rectangle():
                    lock["snapshot"] = dict(snapshot)
                else:
                    lock["snapshot"] = {**snapshot, "rectangle": None}
        if result.get("ok") is not True:
            # A refused verification also drops the lock (same rule lock_window
            # applies to its own failed verify).  Reporting locked:true here let
            # a caller that reads `locked` believe the target stayed locked after
            # a refusal — the state D116 recorded — and a later verify could then
            # resurrect the lock by accident.  `released_lock` keeps the refused
            # identity available for diagnosis.
            self._window_lock = None
        return result

    def _evaluate_window_lock(self, activate: bool = True) -> dict:
        """Read-only verification; callers that must not drop the lock use this."""
        lock = getattr(self, "_window_lock", None)
        if not isinstance(lock, dict):
            return {"ok": True, "locked": False}
        state = self._frontmost_window_state()
        if self._state_matches_lock(state, lock):
            return {"ok": True, "locked": True, "active": state, "lock": lock}
        activation = None
        if activate:
            activation = self._activate_locked_window()
            time.sleep(0.2)
            state = self._frontmost_window_state()
            if self._state_matches_lock(state, lock):
                return {
                    "ok": True,
                    "locked": True,
                    "active": state,
                    "lock": lock,
                    "activation": activation,
                }
        return {
            "ok": False,
            "locked": False,
            "code": "window_lock_mismatch",
            "error": "Window lock mismatch",
            "active": state,
            "lock": None,
            "released_lock": lock,
            "activation": activation,
        }

    def _ensure_window_lock(self) -> Optional[dict]:
        # Pointer gating: refuse without discarding a lock whose identity is
        # still valid but which is not foreground right now, so a refused
        # action cannot silently demote a later retry to "unlocked".
        check = self._evaluate_window_lock(activate=True)
        if check.get("ok"):
            return None
        return check

    def _ensure_click_process(self, expected_process_name: Optional[str]) -> Optional[dict]:
        connected = self._connected_process_name()
        normalize = lambda value: str(value or "").lower().removesuffix(".exe")
        connected_normalized = normalize(connected)
        if not expected_process_name:
            if connected_normalized in {"hisecendpointagent", "edrclient"}:
                return {
                    "ok": False,
                    "code": "click_context_required",
                    "error": (
                        "HiSec clicks require expected_process_name to distinguish "
                        "HiSecEndpointAgent from EDRClient"
                    ),
                    "connected_process_name": connected,
                }
            return None
        if normalize(connected) == normalize(expected_process_name):
            return None
        return {
            "ok": False,
            "code": "click_context_mismatch",
            "error": (
                f"Click requires process {expected_process_name!r}, "
                f"but the connected process is {connected!r}"
            ),
            "expected_process_name": expected_process_name,
            "connected_process_name": connected,
        }

    # ── Always-available ──────────────────────────────────────────────────────

    def screenshot(self, path: Optional[str] = None) -> dict:
        """
        Capture the connected window when one is available.  A process-wide
        recording must never return an unrelated full-desktop frame.

        Default location: ~/Desktop/edr-ga-record/artifacts/screenshots/.
        """
        try:
            snapshot = getattr(self, "_connected_window_snapshot", None)
            if isinstance(snapshot, dict) and not self._refresh_connected_window_rectangle():
                return {
                    "ok": False,
                    "error": "connected window rectangle could not be verified",
                }
            snapshot = getattr(self, "_connected_window_snapshot", None)
            rectangle = snapshot.get("rectangle") if isinstance(snapshot, dict) else None
            window_region = None
            origin = [0, 0]
            capture_scope = "screen"
            if isinstance(rectangle, dict) and all(
                key in rectangle for key in ("x", "y", "w", "h")
            ):
                x = int(rectangle["x"])
                y = int(rectangle["y"])
                width = int(rectangle["w"])
                height = int(rectangle["h"])
                if width <= 0 or height <= 0:
                    return {"ok": False, "error": "connected window rectangle is empty"}
                window_region = (x, y, width, height)
                origin = [x, y]
                capture_scope = "window"

            png_bytes, width, height = capture_png(window_region)
            result = {
                "ok": True,
                "image_b64": base64.b64encode(png_bytes).decode("ascii"),
                "width": width,
                "height": height,
                "origin": origin,
                "capture_scope": capture_scope,
            }
            if path is not None:
                output_path = screenshot_path(path)
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(png_bytes)
                result["path"] = output_path
                result["saved_to"] = output_path
            return result
        except Exception as exc:
            return {"ok": False, "error": f"isolated screenshot failed: {exc}"}

    def process_name_for_pid(self, pid: int):
        """Real owning process name for a pid via psutil (declared dep)."""
        try:
            import psutil
            return psutil.Process(int(pid)).name()
        except Exception:
            return None

    def list_windows(self) -> dict:
        """
        Enumerate visible application windows via System Events.

        Returns:
          {"ok": True, "windows": [
              {"app_name": "Finder", "bundle_id": "com.apple.finder",
               "window_title": "Desktop", "pid": 123},
              ...
          ]}

        Note: window_title is best-effort; some apps expose only the app
        name. Window-level enumeration on macOS requires Accessibility
        permission — without it, osascript will fail with "Not authorized".
        """
        # AppleScript: ask System Events for the name of every process
        # that has at least one window, plus its unix id (pid).
        script = (
            'tell application "System Events"\n'
            '  set out to ""\n'
            '  repeat with p in (every process whose visible is true)\n'
            '    set pname to name of p\n'
            '    set pidStr to unix id of p as string\n'
            '    repeat with w in windows of p\n'
            '      try\n'
            '        set wname to name of w\n'
            '      on error\n'
            '        set wname to ""\n'
            '      end try\n'
            '      set out to out & pname & "\\t" & pidStr & "\\t" & wname & "\\n"\n'
            '    end repeat\n'
            '  end repeat\n'
            '  return out\n'
            'end tell\n'
        )
        rc, out = _run_osascript(script, timeout=120)
        if rc != 0:
            # R6①：超时降级到逐进程超时隔离查询（partial/skippedProcesses）；
            # 权限拒绝（-25211）等非超时失败仍立即如实返回。
            if "timeout" in (out or ""):
                fallback = self._list_windows_per_process()
                if fallback.get("ok"):
                    fallback["degraded"] = "system_events_full_enumeration_timeout"
                    return fallback
            return {
                "ok": False,
                "error": (
                    f"osascript list_windows failed (rc={rc}): {out.strip()}. "
                    "Check Accessibility permission for the running process."
                ),
            }

        windows = []
        for line in out.splitlines():
            line = line.rstrip("\r")
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            app_name = parts[0]
            try:
                pid = int(parts[1])
            except ValueError:
                continue
            window_title = parts[2] if len(parts) >= 3 else ""
            windows.append({
                "app_name": app_name,
                "bundle_id": None,  # filled lazily by activate_app
                "window_title": window_title,
                "pid": pid,
                "title": window_title,
                "class_name": app_name,
                "process_id": pid,
                "rectangle": None,
                "visible": False,
                "enabled": True,
            })

        # System Events and CGWindowList can disagree on localized app_name,
        # so correlate by PID/title. That pair is not unique, however: a dict
        # keyed by it would silently assign one CGWindowID to the wrong one of
        # two identically titled windows and discard the other ID.
        def _merge_key(window: dict) -> tuple:
            """Chrome-family apps: System Events appends " - <App Name>" to the
            window name while CGWindowList does not, so the exact pair never
            joins and the on-screen window is listed twice (one copy without a
            handle). Strip that one documented suffix; nothing else is fuzzed,
            because a loose match here would misbind a native ID."""
            title = window.get("window_title") or ""
            app_name = window.get("app_name") or window.get("class_name") or ""
            suffix = f" - {app_name}"
            if app_name and title.endswith(suffix):
                title = title[: -len(suffix)]
            return (window.get("pid"), title)

        by_identity: dict[tuple, list[dict]] = {}
        for window in windows:
            by_identity.setdefault(_merge_key(window), []).append(window)
        cg_by_identity: dict[tuple, list[dict]] = {}
        for window in self._list_windows_cg():
            cg_by_identity.setdefault(_merge_key(window), []).append(window)
        for key, cg_group in cg_by_identity.items():
            system_group = by_identity.get(key, [])
            handles = [item.get("handle") for item in cg_group]
            if (len(cg_group) > 1 and len(system_group) <= len(cg_group)
                    and all(handle is not None for handle in handles)
                    and len(set(handles)) == len(handles)
                    and all(item.get("rectangle") is not None for item in cg_group)):
                # CG gives distinct native identities. Keep its separate
                # windows, but retain System Events' reliable app name.
                # Remove by the SAME normalized key used for grouping: a raw
                # (pid, title) compare never matches a Chrome-family
                # " - <App>" title, which leaves a phantom handle-less copy
                # for every same-titled window (D115).
                windows = [item for item in windows
                           if _merge_key(item) != key]
                for item in cg_group:
                    merged = dict(item)
                    if system_group:
                        merged["app_name"] = system_group[0]["app_name"]
                        merged["class_name"] = system_group[0]["class_name"]
                        merged["source"] = "system_events+cgwindowlist"
                    windows.append(merged)
            elif len(system_group) == len(cg_group) == 1:
                # This is the only case where title/PID proves a one-to-one
                # relationship, so enrichment cannot misbind a native ID.
                existing, item = system_group[0], cg_group[0]
                enriched = False
                if existing.get("rectangle") is None and item.get("rectangle") is not None:
                    existing["rectangle"] = dict(item["rectangle"])
                    enriched = True
                if existing.get("handle") is None and item.get("handle") is not None:
                    existing["handle"] = item["handle"]
                    enriched = True
                if enriched:
                    existing["visible"] = bool(existing.get("handle") and existing.get("rectangle"))
                    existing["source"] = "system_events+cgwindowlist"
            else:
                # Unequal counts or missing native IDs are ambiguous. Expose
                # separate candidates rather than guessing an association.
                windows.extend(cg_group)

        return {"ok": True, "windows": windows, "count": len(windows)}

    def _list_windows_per_process(self) -> dict:
        """超时隔离的降级枚举：逐进程独立 osascript 查询（各 12s，超时跳过
        计入 partial/skippedProcesses），单进程挂起不拖垮整体。"""
        windows: list[dict] = []
        skipped: list[str] = []
        procs_script = (
            'tell application "System Events"\n'
            '  set out to ""\n'
            '  repeat with p in (every process whose visible is true)\n'
            '    set out to out & (name of p) & "\\n"\n'
            '  end repeat\n'
            '  return out\n'
            'end tell\n'
        )
        rc, out = _run_osascript(procs_script, timeout=15)
        if rc != 0:
            return {"ok": False,
                    "error": f"osascript process enumeration failed (rc={rc}): {out.strip()}"}
        for proc_name in [ln.strip() for ln in out.splitlines() if ln.strip()]:
            per_script = (
                'tell application "System Events"\n'
                f'  set pidStr to unix id of process "{proc_name}" as string\n'
                f'  tell process "{proc_name}"\n'
                '    set names to name of every window\n'
                '    set positions to position of every window\n'
                '    set sizes to size of every window\n'
                '    return {names, positions, sizes, pidStr}\n'
                '  end tell\n'
                'end tell\n'
            )
            try:
                rc, out = _run_osascript(per_script, timeout=12)
            except Exception:
                skipped.append(proc_name)
                continue
            if rc != 0:
                skipped.append(proc_name)
                continue
            windows.extend(_parse_system_events_window_triple(out, proc_name))
        result = {"ok": True, "count": len(windows), "windows": windows}
        if skipped:
            result["partial"] = True
            result["skippedProcesses"] = skipped
        return result



    def _list_windows_cg(self, *, strict: bool = False) -> list[dict]:
        """Best-effort visible window enumeration through CGWindowList.

        System Events can miss Qt windows from HiSecEndpoint/EDRClient even when
        they are visible. Use the system Swift runtime instead of Python Quartz
        so this fallback does not add a pyobjc dependency.
        """
        script = r'''
import Foundation
import CoreGraphics

let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
guard let info = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
    print("[]")
    exit(0)
}

let windows = info.compactMap { item -> [String: Any]? in
    guard let owner = item[kCGWindowOwnerName as String] as? String, !owner.isEmpty else {
        return nil
    }
    let title = item[kCGWindowName as String] as? String ?? ""
    let pid = item[kCGWindowOwnerPID as String] as? Int ?? 0
    let bounds = item[kCGWindowBounds as String] as? [String: Any] ?? [:]
    let number = item[kCGWindowNumber as String] as? Int ?? 0
    return [
        "owner": owner,
        "title": title,
        "pid": pid,
        "bounds": bounds,
        "number": number,
    ]
}

let data = try JSONSerialization.data(withJSONObject: windows, options: [])
print(String(data: data, encoding: .utf8) ?? "[]")
'''
        try:
            cp = subprocess.run(
                ["/usr/bin/swift", "-"],
                input=script,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            if strict:
                raise ValueError("window_inventory_unavailable") from exc
            return []
        if cp.returncode != 0:
            if strict:
                raise ValueError("window_inventory_unavailable")
            return []

        try:
            raw_windows = json.loads(cp.stdout or "[]")
        except json.JSONDecodeError as exc:
            if strict:
                raise ValueError("window_inventory_unavailable") from exc
            return []

        windows: list[dict] = []
        for item in raw_windows or []:
            try:
                owner = str(item.get("owner") or "")
                title = str(item.get("title") or "")
                pid = item.get("pid")
                if not owner:
                    continue
                bounds = item.get("bounds") or {}
                rectangle = None
                if bounds:
                    rectangle = {
                        "x": int(bounds.get("X", 0)),
                        "y": int(bounds.get("Y", 0)),
                        "w": int(bounds.get("Width", 0)),
                        "h": int(bounds.get("Height", 0)),
                    }
                number = item.get("number")
                windows.append({
                    "app_name": owner,
                    "bundle_id": None,
                    "window_title": title,
                    "pid": int(pid) if pid is not None else None,
                    "title": title,
                    "class_name": owner,
                    "process_id": int(pid) if pid is not None else None,
                    # CGWindowNumber, under the same key the Windows backend
                    # uses for its HWND: a window's identity survives the
                    # title changes that a title-keyed scope cannot follow.
                    "handle": int(number) if number else None,
                    "rectangle": rectangle,
                    "visible": bool(number and rectangle),
                    "enabled": True,
                    "source": "cgwindowlist",
                })
            except Exception as exc:
                if strict:
                    raise ValueError("window_inventory_unavailable") from exc
                continue
        return windows

    def is_window_open(
        self,
        title_re: Optional[str] = None,
        process_name: Optional[str] = None,
        class_name: Optional[str] = None,
    ) -> dict:
        """
        Check whether any visible window matches the given criteria.

        - process_name: matched against the application name (case-insensitive substring).
        - title_re: matched against the window title as a regex.
        - class_name: not applicable on macOS; included for API symmetry
          with the Windows backend.

        At least one of process_name / title_re must be provided.
        """
        if not process_name and not title_re:
            return {"ok": False, "error": "process_name or title_re is required"}

        proc_lc = process_name.lower() if process_name else None
        connected_name = (getattr(self, "_connected_app", None) or "").lower()
        connected_instance = getattr(self, "_connected_app_instance", None)
        if proc_lc and connected_instance is not None and proc_lc in connected_name:
            try:
                wins = connected_instance.windows()
                if wins:
                    normalized = []
                    for w in wins:
                        try:
                            rect = w.rectangle()
                            win_info = getattr(w, "_win_info", {}) if isinstance(getattr(w, "_win_info", {}), dict) else {}
                            normalized.append({
                                "app_name": getattr(self, "_connected_app", process_name) or process_name,
                                "bundle_id": None,
                                "window_title": win_info.get("title", ""),
                                "pid": win_info.get("pid"),
                                "title": win_info.get("title", ""),
                                "class_name": getattr(self, "_connected_app", process_name) or process_name,
                                "process_id": win_info.get("pid"),
                                "handle": win_info.get("handle"),
                                "rectangle": {
                                    "x": rect.left,
                                    "y": rect.top,
                                    "w": rect.width(),
                                    "h": rect.height(),
                                },
                                "visible": rect.width() > 0 and rect.height() > 0,
                                "enabled": True,
                            })
                        except Exception:
                            continue
                    if pat := (re.compile(title_re) if title_re else None):
                        normalized = [
                            window for window in normalized
                            if pat.search(window.get("window_title") or "")
                        ]
                    if normalized:
                        return {
                            "ok": True,
                            "found": True,
                            "windows": normalized,
                            "count": len(normalized),
                        }
            except Exception:
                pass

        listed = self.list_windows()
        if not listed.get("ok"):
            return listed

        pat = re.compile(title_re) if title_re else None
        proc_lc = process_name.lower() if process_name else None

        matches = []
        for w in listed["windows"]:
            if proc_lc and not self._window_owned_by_process(w, proc_lc):
                continue
            if pat and not pat.search(w.get("window_title") or ""):
                continue
            matches.append(w)

        if proc_lc:
            # HiSecEndpoint is a substring of HiSecEndpointAgent. Prefer the
            # exact process owner so callers do not attach to the agent window.
            matches.sort(
                key=lambda window: (window.get("app_name") or "").lower() != proc_lc
            )

        # macOS HiSec windows are sometimes surfaced by System Events with
        # generic AX wrapper names/titles. If the normal match path fails,
        # fall back to known HiSec heuristics so `connect()`/`wait_window()`
        # remain stable even when the accessibility title is polluted.
        # Fallback for HiSec windows whose window title is generic/polluted.
        # Only apply keyword fallback to windows whose app_name is also HiSec-related
        # to avoid false positives from generic English words like "agent"/"endpoint"
        # matching unrelated windows (e.g. "hermes-agent", "some-endpoint").
        if not matches and proc_lc and not title_re:
            hisec_agent_name = "hisecendpointagent" in proc_lc
            edr_client_name = "edrclient" in proc_lc or "hisecendpoint" in proc_lc
            if hisec_agent_name or edr_client_name:
                for w in listed["windows"]:
                    app_name = (w.get("app_name") or "").lower()
                    # Only consider this window if its app_name is also HiSec-related
                    app_relevant = (
                        "hisec" in app_name or "safra" in app_name or
                        "edr" in app_name or "endpoint" in app_name
                    )
                    if not app_relevant:
                        continue
                    title = (w.get("window_title") or "").lower()
                    if hisec_agent_name:
                        if "华为智能终端安全系统" in title or "hisecendpointagent" in title or "hisec" in title:
                            matches.append(w)
                    elif edr_client_name:
                        if "华为hisec endpoint" in title or "hisec endpoint" in title or "hisec" in title or "edrclient" in title or "bagenericobject" in title:
                            matches.append(w)
                    if matches:
                        break

        return {
            "ok": True,
            "found": len(matches) > 0,
            "windows": matches,
            "count": len(matches),
        }

    def wait_window(
        self,
        title_re: Optional[str] = None,
        process_name: Optional[str] = None,
        class_name: Optional[str] = None,
        timeout: float = 10.0,
        interval: float = 0.5,
    ) -> dict:
        """Poll is_window_open until match or timeout."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = self.is_window_open(
                title_re=title_re, process_name=process_name, class_name=class_name,
            )
            if r.get("ok") and r.get("found"):
                return r
            last = r
            time.sleep(interval)
        if isinstance(locals().get("last"), dict):
            return {
                "ok": False,
                "error": "timeout",
                "found": False,
                "windows": last.get("windows", []),
                "count": last.get("count", 0),
            }
        return {"ok": False, "error": "timeout", "found": False, "windows": [], "count": 0}

    def activate_app(
        self,
        app_name: Optional[str] = None,
        bundle_id: Optional[str] = None,
        window_timeout: float = 5.0,
    ) -> dict:
        """
        Bring an app to the foreground. Provide either app_name ("Finder")
        or bundle_id ("com.apple.finder"). One of them is required.
        """
        if not app_name and not bundle_id:
            return {"ok": False, "error": "activate_app requires app_name or bundle_id"}

        target_pid = self._pid_for_bundle(bundle_id) if bundle_id else None
        target_window = None
        if app_name:
            listed = self.list_windows()
            if listed.get("ok"):
                exact = [
                    window for window in listed.get("windows", [])
                    if (window.get("app_name") or "").casefold() == app_name.casefold()
                    and window.get("pid") is not None
                ]
                if exact:
                    target_window = exact[0]
                    target_pid = int(target_window["pid"])
            if target_pid is None:
                target_pid = self._pid_for_app(app_name)

        if bundle_id:
            script = f'tell application id {_applescript_string(bundle_id)} to activate'
        else:
            script = f'tell application {_applescript_string(app_name)} to activate'
        app_rc, app_out = _run_osascript(script, timeout=10)

        pid_rc = None
        pid_out = ""
        if target_pid is not None:
            pid_script = (
                'tell application "System Events"\n'
                f'  set matches to every process whose unix id is {target_pid}\n'
                '  if (count of matches) is 0 then error "process not found"\n'
                '  set frontmost of first item of matches to true\n'
                'end tell\n'
            )
            pid_rc, pid_out = _run_osascript(pid_script, timeout=10)

        method = "pid" if pid_rc == 0 else "application"
        active = self._frontmost_window_state()
        if (
            target_pid is not None
            and active.get("pid") != target_pid
            and target_window is not None
            and _allow_real_mouse_actions()
        ):
            rectangle = target_window.get("rectangle") or {}
            if rectangle.get("w") and rectangle.get("h"):
                x = int(rectangle["x"] + rectangle["w"] / 2)
                y = int(rectangle["y"] + min(16, rectangle["h"] / 2))
                click_rc, click_out = _run(["cliclick", f"c:{x},{y}"], timeout=5)
                if click_rc == 0:
                    method = "window_header_click"
                    time.sleep(0.2)
                    active = self._frontmost_window_state()
                else:
                    pid_out = f"{pid_out}; header click failed: {click_out.strip()}"

        if app_rc != 0 and pid_rc != 0 and active.get("pid") != target_pid:
            return {
                "ok": False,
                "error": (
                    f"activate_app failed (app rc={app_rc}): {app_out.strip()}; "
                    f"pid rc={pid_rc}: {pid_out.strip()}"
                ),
            }
        # The AppleScript `activate` call may succeed while the process has
        # no GUI window (or while launch is still in progress). A product run
        # cannot lock or observe that state, so require a real enumerated
        # window instead of reporting a false activation success.
        deadline = time.monotonic() + max(0.0, window_timeout)
        visible_windows = []
        while True:
            if target_pid is None:
                target_pid = (self._pid_for_bundle(bundle_id) if bundle_id else None)
                if target_pid is None and app_name:
                    target_pid = self._pid_for_app(app_name)
            listed = self.list_windows()
            if listed.get("ok") and target_pid is not None:
                visible_windows = [
                    window for window in listed.get("windows", ())
                    if window.get("pid") == target_pid
                ]
            if visible_windows or time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        if not visible_windows:
            return {
                "ok": False,
                "code": "product_window_missing",
                "error": "application started but no owned window became visible",
                "app_name": app_name,
                "bundle_id": bundle_id,
                "pid": target_pid,
            }
        # A listed window is not necessarily a restored one: a minimized (or
        # otherwise off-screen) window still appears in `list_windows` with a
        # null rectangle (#205 family).  Claiming a plain success here is what
        # let a caller believe the locked window had come back when it had not.
        # `restored` states what was actually observed: an on-screen, positioned
        # window owned by the target process.
        onscreen = [
            window for window in visible_windows
            if window.get("handle") is not None
            and isinstance(window.get("rectangle"), Mapping)
        ]
        if not onscreen:
            active = self._frontmost_window_state()
            return {
                "ok": False,
                "code": "activation_no_visible_window",
                "error": (
                    "application is running but no owned window is on-screen "
                    "(the window may be minimized or hidden)"
                ),
                "app_name": app_name,
                "bundle_id": bundle_id,
                "pid": target_pid,
                "method": method,
                "active": active,
                "window_found": True,
                "restored": False,
            }
        return {
            "ok": True,
            "app_name": app_name,
            "bundle_id": bundle_id,
            "pid": target_pid,
            "method": method,
            "active": active,
            "window_found": True,
            "restored": True,
        }

    # ── 本 run 强实例跟踪(§7.4/§8;macOS 原生实装) ─────────────────────────

    def _lifecycle_candidate_pids(self) -> list[int]:
        """All on-screen application pids AXObserver can subscribe to.

        AXUIElementCreateApplication takes a pid, so the source needs the
        pid set up front. On-screen ownership (not "every running process")
        keeps the subscription list to things that can own a window.
        """
        return sorted({
            int(window["pid"]) for window in self._list_windows_cg()
            if window.get("pid")
        })

    def _lifecycle_existing_windows(self) -> list[dict]:
        """Baseline windows: handle==CGWindowID equals the lock/binding id."""
        return [
            {"handle": window["handle"], "pid": window.get("pid"),
             "root_control_id": None, "class_name": window.get("class_name")}
            for window in self._list_windows_cg()
            if window.get("handle") is not None
        ]

    def lifecycle_event_stream(self):
        """本 run 原生生命周期事件源:AXObserver(round-65 落地,D89 修法)。

        与 Windows 的 ``SetWinEventHook`` 源同协议,但覆盖**严格更弱**:
        AXObserverCreate 按 pid,没有全局 hook —— start 之后才出现、且在
        下次枚举前又消失的进程,其窗口事件观测不到。源的 ``limitations``
        如实声明这一点;不得把它当作与 Windows 全局源等价。

        window id 取自 ``_AXUIElementGetWindow``(CGWindowID),与 backend
        的 ``handle`` 是同一 ID 空间 —— 实测 3489/3515 完全一致
        (evidence/round65)。TCC 拒绝在源的 ``failure_code`` 上是稳定的
        ``accessibility_permission_denied``。
        """
        from .macos_instance_events import MacOSAXObserverSource
        return MacOSAXObserverSource(
            app_pids_provider=self._lifecycle_candidate_pids,
            existing_windows_provider=self._lifecycle_existing_windows,
        )

    def window_sequence_capability(self) -> dict:
        """同 Windows:显式 decided_by=instance-tracker — 能力由 server 侧
        RunInstanceTracker 按本 run 真实事件源/代际/覆盖事实判定,backend
        不自报 strong。"""
        return {"decided_by": "instance-tracker",
                "note": ("capability decided by this run's "
                         "instance tracker; backend does not self-report "
                         "strong")}

    def activate_edr(
        self,
        exe_path: Optional[str] = None,
        wait: bool = True,
        timeout: float = 15.0,
        edr_widget_auto_id: Optional[str] = None,
    ) -> dict:
        # activate_edr rewrites the session's connected state directly
        # (_mark_edr_client_connected / swift helper). A window lock left
        # over from before describes the old window and must not survive
        # the rebind; an already-open path reconnecting the same window
        # keeps its ownership chain.
        result = self._activate_edr_impl(
            exe_path=exe_path, wait=wait, timeout=timeout,
            edr_widget_auto_id=edr_widget_auto_id,
        )
        released = release_window_lock_if_window_changed(self)
        if released is not None:
            result = dict(result)
            result["released_window_lock"] = released
        return result

    def _activate_edr_impl(
        self,
        exe_path: Optional[str] = None,
        wait: bool = True,
        timeout: float = 15.0,
        edr_widget_auto_id: Optional[str] = None,
    ) -> dict:
        """
        macOS-specific: ensure both HiSecEndpointAgent and EDRClient windows
        are visible.

        Core principle: process_found cannot represent window_found.
        The reliable success signal is the visible window pair, not only a
        process hit.

        The target application/window is EDRClient ("华为HiSec Endpoint").
        HiSecEndpointAgent ("华为智能终端安全系统") is the entry window and must
        also be visible for the E2E window-pair contract.

        Flow:
        1. Ensure HiSecEndpointAgent is visible via the app bundle or
           `HiSecEndpointAgent cmd ui`.
        2. Open EDRClient through
        /Applications/HiSecEndpoint.app/Contents/script/root_start_client.sh.
        That script requires root privileges, so we call it with `sudo -n`:
           it succeeds only when the server account can sudo without an
           interactive password prompt.
        3. If that fails or does not produce the EDRClient window, click
           "前往安全防护中心" in HiSecEndpointAgent — the same action a human
           user would take.

        exe_path: optional path to a custom HiSecEndpointAgent binary.
        wait:    if True, poll for the EDRClient window to appear (up to timeout).
        timeout: seconds to wait for process/window appearance.
        edr_widget_auto_id: not used on macOS; accepted for API symmetry.

        IMPORTANT: Do NOT redirect stdout/stderr. HiSecEndpointAgent opens a Qt
        window that gets placed offscreen (OnScreen=false) if output is sent to /dev/null.

        Returns:
          {
            "ok": true/false,
            "stage": "done" / "fallback_main_window_not_found" / "client_window_not_found",
            "backend": "macos_accessibility",
            "target_application": "EDRClient",
            "entry_application": "HiSecEndpointAgent",
            "already_open": true,  -- when EDRClient window is already visible
            "main": {
              "process_found": bool,
              "window_found": bool,
              "window_title": "华为智能终端安全系统",
              "activated_by": "HiSecEndpointAgent cmd ui",
              "cmd_ui_attempted": bool
            },
            "client": {
              "process_found": bool,
              "root_start_client": {"attempted": bool, "ok": bool, "error": str},
              "clicked": bool,
              "click_method": "ax_press" / "cgevent_center" / null,
              "window_found": bool,
              "window_title": "华为HiSec Endpoint"
            }
          }

        ok=true only when both main.window_found and client.window_found are
        true.
        """
        import subprocess as _subprocess
        import os as _os

        try:
            from ..product_profiles import INSTALLED_PRODUCT_SPECS
        except ImportError:  # target-local deployment
            from product_profiles import INSTALLED_PRODUCT_SPECS
        application = INSTALLED_PRODUCT_SPECS[("macos_hisec", "macos_accessibility")][
            "application"]

        HISEC_AGENT_BIN = exe_path or application["entry_path"]
        HISEC_APP_BUNDLE = application["path"]
        ROOT_START_CLIENT = str(Path(HISEC_APP_BUNDLE) / "Contents/script/root_start_client.sh")
        CLICK_HELPER = (
            Path(__file__).resolve().parents[1]
            / "scripts" / "macos" / "click_security_center.swift"
        )

        def _proc_exists(name: str) -> bool:
            rc, _ = _run(["pgrep", "-f", name], timeout=5)
            return rc == 0

        def _hisec_window_visible() -> bool:
            """Check HiSecEndpointAgent main window via System Events."""
            rc, out = _run_osascript(
                'tell application "System Events" to get name of every window of process "HiSecEndpointAgent"',
                timeout=5,
            )
            return rc == 0 and "华为智能终端安全系统" in out

        def _bring_hisec_to_front() -> dict:
            """
            Bring the HiSec entry window to the foreground.
            The click helper depends on the window actually being visible and
            frontmost; a visible-but-not-active window can leave the target
            button inaccessible.
            """
            attempts = [
                ('tell application "HiSecEndpointAgent" to activate', "activate_app"),
                (
                    'tell application "System Events" to set frontmost of process "HiSecEndpointAgent" to true',
                    "system_events_frontmost",
                ),
            ]
            details = []
            for script, method in attempts:
                rc, out = _run_osascript(script, timeout=5)
                details.append({
                    "method": method,
                    "ok": rc == 0,
                    "rc": rc,
                    "error": "" if rc == 0 else out.strip(),
                })
                if rc == 0:
                    # Give the window manager a beat to update frontmost state.
                    time.sleep(0.4)
                    return {"ok": True, "method": method, "attempts": details}
            return {"ok": False, "attempts": details}

        def _launch_hisec_bundle() -> dict:
            if not Path(HISEC_APP_BUNDLE).exists():
                return {
                    "attempted": False,
                    "ok": False,
                    "error": "HiSecEndpoint.app not found",
                    "path": HISEC_APP_BUNDLE,
                }
            rc, out = _run(["open", HISEC_APP_BUNDLE], timeout=10)
            return {
                "attempted": True,
                "ok": rc == 0,
                "returncode": rc,
                "error": "" if rc == 0 else out.strip(),
                "path": HISEC_APP_BUNDLE,
            }

        def _edr_client_window_visible_cg() -> tuple[bool, str, str]:
            """
            Check EDRClient window via CGWindowListCopyWindowInfo.
            Returns (found, window_title, detected_by).
            This catches Qt windows that osascript/System Events may miss.
            Uses only CoreGraphics framework (no AppKit) for broad compatibility.
            Filters by owner == "HiSecEndpoint" (Qt app bundle name) and window
            bounds >= 800x500 to avoid stub/offscreen windows.
            """
            script = (
                'use framework "CoreGraphics"\n'
                'set wList to CGWindowListCopyWindowInfo(17, 0)\n'
                'set matchedTitle to ""\n'
                'repeat with w in wList\n'
                '    try\n'
                '        set owner to "" & (kCGWindowOwnerName of w as string)\n'
                '        if owner is "HiSecEndpoint" then\n'
                '            try\n'
                '                set wName to "" & (kCGWindowName of w as string)\n'
                '            on error\n'
                '                set wName to ""\n'
                '            end try\n'
                '            if wName contains "HiSec" or wName contains "华为" or wName contains "Endpoint" then\n'
                '                set matchedTitle to wName\n'
                '                exit repeat\n'
                '            end if\n'
                '        end if\n'
                '    end try\n'
                'end repeat\n'
                'return matchedTitle\n'
            )
            rc, out = _run(["osascript", "-e", script], timeout=5)
            if rc != 0:
                return False, "", "cgwindowlist"
            title = out.strip()
            # title is "missing value" (None) when window has no name — still OK if owner matched
            if title and title != "missing value":
                return True, title, "cgwindowlist"
            return False, "", "cgwindowlist"

        def _edr_client_window_visible() -> tuple[bool, str, str]:
            """
            Check EDRClient window via BOTH osascript/System Events AND CGWindowList.
            Returns (found, window_title, detected_by).
            Qt windows may only be visible via CGWindowList; we accept either method.
            """
            # Method 1: osascript System Events
            rc, out = _run_osascript(
                'tell application "System Events" to get name of every window of process "EDRClient"',
                timeout=5,
            )
            if rc == 0 and "华为HiSec Endpoint" in out:
                return True, "华为HiSec Endpoint", "system_events"
            # Method 2: CGWindowList (may catch Qt windows that System Events misses)
            found, title, _ = _edr_client_window_visible_cg()
            if found:
                return True, title, "cgwindowlist"
            return False, "", "system_events"

        def _click_security_center(method: str = "auto") -> tuple[bool, str, str, bool, dict]:
            """
            Call the helper script with the specified click method.
            method: "auto" | "ax_press" | "cgevent_center"

            Returns (clicked, click_method, error_message, client_window_found, window_bounds).
            - clicked: True if the helper's click action succeeded
            - click_method: the actual method used ("ax_press" or "cgevent_center")
            - error_message: non-empty when clicked=False
            - client_window_found: True when the EDRClient window was detected by the helper
            - window_bounds: {"x", "y", "w", "h"} when client_window_found is True
            """
            rc, out = _run(["/usr/bin/swift", str(CLICK_HELPER), "--method", method], timeout=10)
            import json as _json
            try:
                data = _json.loads(out.strip())
                ok = bool(data.get("ok", False))
                clicked = ok
                click_method_out = data.get("click_method", method)
                bounds = data.get("window_bounds", {})
                error = ""
                if not ok:
                    error = str(data.get("error", "")).strip()
                return clicked, click_method_out, error, data.get("client_window_found", False), bounds
            except _json.JSONDecodeError:
                pass
            # Fallback: old "OK <method>" plain text format
            if rc == 0 and out.startswith("OK "):
                actual_method = out.strip().split(" ")[1]
                return True, actual_method, "", False, {}
            err = out.strip()
            if not err:
                err = f"swift exited rc={rc}"
            return False, "", err, False, {}

        def _run_root_start_client() -> dict:
            """
            Try the official HiSec root launcher without prompting for a password.
            Returns a structured result so callers can see why the fallback path
            was used.
            """
            if not Path(ROOT_START_CLIENT).exists():
                return {
                    "attempted": False,
                    "ok": False,
                    "error": "root_start_client.sh not found",
                    "path": ROOT_START_CLIENT,
                }

            rc, out = _run(["/usr/bin/sudo", "-n", ROOT_START_CLIENT], timeout=15)
            return {
                "attempted": True,
                "ok": rc == 0,
                "returncode": rc,
                "error": "" if rc == 0 else out.strip(),
                "path": ROOT_START_CLIENT,
            }

        def _mark_edr_client_connected() -> dict:
            """
            Best-effort record of the EDRClient window as the connected target.
            This keeps later backend state aligned with the app we actually
            activated; HiSecEndpointAgent is the required entry window.
            """
            pid = self._pid_for_app("EDRClient") or getattr(self, "_connected_pid", None)
            found, title, detected_by = _edr_client_window_visible()
            if found:
                self._connected_pid = pid
                self._connected_app = "EDRClient"
                self._connected_window_snapshot = {
                    "pid": pid,
                    "title": title or "华为HiSec Endpoint",
                    "owner": "HiSecEndpoint",
                    "rectangle": {"x": 0, "y": 0, "w": 800, "h": 600},
                }
                self._connected_app_instance = _MacOSConnectedApp(self)
                return {"ok": True, "pid": self._connected_pid, "title": self._connected_window_snapshot["title"], "detected_by": detected_by}
            return {"ok": False, "error": "EDRClient window not visible"}

        def _result(
            *,
            ok: bool,
            stage: str,
            already_open: bool,
            main_window_found: bool,
            hisec_process_found: bool,
            cmd_ui_attempted: bool,
            client_window_found: bool,
            root_start_client: dict,
            click_attempts: list,
            successful_click_method: Optional[str],
            click_error: str,
            detected_window_title: str,
            detected_by: Optional[str],
            connected: Optional[dict] = None,
            error: Optional[str] = None,
            activated_by: str = "HiSecEndpointAgent cmd ui",
        ) -> dict:
            out = {
                "ok": ok,
                "stage": stage,
                "backend": "macos_accessibility",
                "target_application": "EDRClient",
                "entry_application": "HiSecEndpointAgent",
                "already_open": already_open,
                "main": {
                    "application": "HiSecEndpointAgent",
                    "role": "fallback_entry_window",
                    "process_found": hisec_process_found,
                    "window_found": main_window_found,
                    "window_title": "华为智能终端安全系统",
                    "activated_by": activated_by,
                    "cmd_ui_attempted": cmd_ui_attempted,
                },
                "client": {
                    "application": "EDRClient",
                    "role": "target_window",
                    "process_found": _proc_exists("EDRClient"),
                    "root_start_client": root_start_client,
                    "clicked": successful_click_method is not None,
                    "click_attempts": click_attempts,
                    "successful_click_method": successful_click_method,
                    "click_error": click_error,
                    "window_found": client_window_found,
                    "window_title": detected_window_title or "华为HiSec Endpoint",
                    "detected_by": detected_by,
                    "connected": connected or {"ok": False},
                },
            }
            if error:
                out["error"] = error
            return out

        # Stage 1: check process existence (separate from window existence)
        hisec_process_found = _proc_exists("HiSecEndpointAgent")

        # Stage 2: check if the target EDRClient window already exists
        main_window_found = _hisec_window_visible()
        # Stage 1: check if EDRClient window is already visible.
        client_window_found, detected_window_title, detected_by = _edr_client_window_visible()

        root_start_client = {
            "attempted": False,
            "ok": False,
            "error": "not needed",
            "path": ROOT_START_CLIENT,
        }
        click_attempts = []       # list of {method, error} per attempt
        click_errors = []          # all errors seen (for structured return)
        successful_click_method = None
        cmd_ui_attempted = False
        activated_by = "HiSecEndpointAgent cmd ui"

        def _ensure_hisec_entry_window() -> Optional[dict]:
            """
            Ensure the HiSecEndpointAgent entry window is visible before any
            success return. This keeps macOS aligned with the Windows flow:
            main entry window first, target EDRClient window second.
            """
            nonlocal main_window_found
            nonlocal hisec_process_found
            nonlocal cmd_ui_attempted
            nonlocal activated_by

            if main_window_found:
                _bring_hisec_to_front()
                return None

            cmd_ui_attempted = True
            if not Path(HISEC_AGENT_BIN).exists():
                return _result(
                    ok=False,
                    stage="main_window_not_found",
                    already_open=False,
                    main_window_found=False,
                    hisec_process_found=hisec_process_found,
                    cmd_ui_attempted=False,
                    client_window_found=client_window_found,
                    root_start_client=root_start_client,
                    click_attempts=click_attempts,
                    successful_click_method=None,
                    click_error="HiSecEndpointAgent binary not found",
                    detected_window_title=detected_window_title,
                    detected_by=detected_by,
                    error="HiSecEndpointAgent binary not found",
                    activated_by=activated_by,
                )

            bundle_launch = _launch_hisec_bundle()
            if bundle_launch.get("ok"):
                activated_by = f"open {HISEC_APP_BUNDLE}"
                deadline = time.time() + min(timeout, 3.0)
                while time.time() < deadline:
                    if _hisec_window_visible():
                        main_window_found = True
                        break
                    time.sleep(0.4)
                if not main_window_found:
                    bundle_launch["error"] = (
                        "open returned success, but HiSecEndpointAgent window did not appear within 3s"
                    )

            if not main_window_found:
                activated_by = "HiSecEndpointAgent cmd ui"
                # IMPORTANT: do not redirect stdout/stderr; the GUI can go offscreen.
                _subprocess.Popen(
                    [HISEC_AGENT_BIN, "cmd", "ui"],
                    cwd=str(Path(HISEC_AGENT_BIN).parent),
                    env=_os.environ.copy(),
                )
                hisec_process_found = True

                deadline = time.time() + timeout
                while time.time() < deadline:
                    if _hisec_window_visible():
                        main_window_found = True
                        break
                    time.sleep(0.5)
                else:
                    found, title, detection_method = _edr_client_window_visible()
                    return _result(
                        ok=False,
                        stage="main_window_not_found",
                        already_open=False,
                        main_window_found=False,
                        hisec_process_found=hisec_process_found,
                        cmd_ui_attempted=True,
                        client_window_found=found,
                        root_start_client=root_start_client,
                        click_attempts=click_attempts,
                        successful_click_method=None,
                        click_error="main window did not appear within timeout",
                        detected_window_title=title,
                        detected_by=detection_method if found else None,
                        error="HiSecEndpointAgent window did not appear within timeout",
                        activated_by=activated_by,
                    )

            _bring_hisec_to_front()
            return None

        entry_error = _ensure_hisec_entry_window()
        if entry_error is not None:
            return entry_error

        # already_open means the target app window is visible.  CGWindowList
        # can report a stale window (process killed but X window still in the
        # list), so when the initial detection came from CGWindowList we use
        # the helper's strict bounds check (width>=800 && height>=500) to
        # confirm before accepting already_open=True.
        if client_window_found and detected_by == "cgwindowlist":
            _, _, _, helper_found, _ = _click_security_center(method="ax_press")
            if not helper_found:
                client_window_found = False
                detected_window_title = ""
                detected_by = None

        already_open = client_window_found
        if already_open:
            connected = _mark_edr_client_connected()
            return _result(
                ok=True,
                stage="done",
                already_open=True,
                main_window_found=main_window_found,
                hisec_process_found=hisec_process_found,
                cmd_ui_attempted=cmd_ui_attempted,
                client_window_found=True,
                root_start_client=root_start_client,
                click_attempts=click_attempts,
                successful_click_method=None,
                click_error="",
                detected_window_title=detected_window_title,
                detected_by=detected_by,
                connected=connected,
                activated_by=activated_by,
            )

        # Stage 3: primary EDRClient path. At this point the
        # HiSecEndpointAgent entry window is already visible.
        root_start_client = _run_root_start_client()
        if root_start_client.get("ok"):
            deadline = time.time() + min(timeout, 5.0)
            while time.time() < deadline:
                found, title, detection_method = _edr_client_window_visible()
                if found:
                    connected = _mark_edr_client_connected()
                    return _result(
                        ok=True,
                        stage="done",
                        already_open=False,
                        main_window_found=main_window_found,
                        hisec_process_found=_proc_exists("HiSecEndpointAgent"),
                        cmd_ui_attempted=cmd_ui_attempted,
                        client_window_found=True,
                        root_start_client=root_start_client,
                        click_attempts=click_attempts,
                        successful_click_method=None,
                        click_error="",
                        detected_window_title=title,
                        detected_by=detection_method,
                        connected=connected,
                        activated_by=activated_by,
                    )
                time.sleep(0.5)
            root_start_client["error"] = (
                "root_start_client.sh returned success, but EDRClient window "
                "did not appear within 5s"
            )

        # Stage 4: fallback click from HiSecEndpointAgent to open EDRClient.
        if not client_window_found:
            for click_method_label in ["ax_press", "cgevent_center", "auto"]:
                _bring_hisec_to_front()
                clicked, actual_method, click_err, helper_client_found, helper_bounds = _click_security_center(method=click_method_label)
                click_attempts.append({
                    "method": actual_method or click_method_label,
                    "clicked": clicked,
                    "helper_window_found": helper_client_found,
                    "error": click_err if not clicked else "",
                })
                if not clicked:
                    click_errors.append(click_err)

                if helper_client_found:
                    # The helper confirmed the EDRClient window appeared.
                    # Record PID from pgrep — osascript cannot see Qt windows.
                    edr_pid = None
                    ps_rc, ps_out = _run(["pgrep", "-a", "HiSecEndpoint"], timeout=5)
                    if ps_rc == 0:
                        import re
                        m = re.search(r"^\s*(\d+)", ps_out.strip())
                        if m:
                            edr_pid = int(m.group(1))
                    if edr_pid:
                        self._connected_pid = edr_pid
                        self._connected_app = "EDRClient"
                    self._connected_app_instance = _MacOSConnectedApp(self)
                    client_window_found = True
                    successful_click_method = actual_method
                    detected_by = "swift_helper"
                    detected_window_title = "华为HiSec Endpoint"
                    break
                elif clicked:
                    # Click succeeded but window detection missed it — poll briefly
                    deadline = time.time() + 2.0
                    while time.time() < deadline:
                        found, title, detection_method = _edr_client_window_visible()
                        if found:
                            client_window_found = True
                            successful_click_method = actual_method
                            detected_by = detection_method
                            detected_window_title = title
                            break
                        time.sleep(0.3)

                if client_window_found:
                    break  # Success — don't try second click method

        ok = client_window_found
        stage = "done" if ok else "client_window_not_found"

        # Final activation error: prefer click helper errors, otherwise report
        # why the root_start_client path did not produce a visible window.
        final_click_error = click_errors[-1] if click_errors else root_start_client.get("error", "")

        connected = _mark_edr_client_connected() if client_window_found else {"ok": False}

        # ── P0 enhanced diagnostics: snapshot state at failure time ──
        # These fields are only populated when the E2E fails so the caller
        # can see exactly why client_window_not_found was reached.
        diagnostics: dict[str, Any] = {}
        if not ok:
            # 1. EDRClient process state
            edr_proc_rc, edr_proc_out = _run(["pgrep", "-a", "EDRClient"], timeout=5)
            diagnostics["edrclient_process"] = {
                "running": edr_proc_rc == 0,
                "ps_line": edr_proc_out.strip() or None,
            }
            # 2. Full window list at failure time (cross-check what was visible)
            lw = self.list_windows()
            diagnostics["windows_at_failure"] = lw.get("windows", []) if lw.get("ok") else lw
            # 3. CGWindowList EDRClient check (may catch windows osascript misses)
            cg_found, cg_title, _ = _edr_client_window_visible_cg()
            diagnostics["cgwindowlist_edrclient"] = {
                "found": cg_found,
                "title": cg_title or None,
            }

        ret = _result(
            ok=ok,
            stage=stage,
            already_open=False,
            main_window_found=main_window_found,
            hisec_process_found=hisec_process_found,
            cmd_ui_attempted=cmd_ui_attempted,
            client_window_found=client_window_found,
            root_start_client=root_start_client,
            click_attempts=click_attempts,
            successful_click_method=successful_click_method,
            click_error=final_click_error,
            detected_window_title=detected_window_title,
            detected_by=detected_by,
            connected=connected,
            error=None if ok else final_click_error,
            activated_by=activated_by,
        )
        if diagnostics:
            ret["diagnostics"] = diagnostics
        return ret

    def _point_hit_test(self, x: int, y: int) -> dict | None:
        """Ask Accessibility which window would receive a click at (x, y).

        ``AXUIElementCopyElementAtPosition`` reports the element that owns the
        point *after* the window server has applied input pass-through, so a
        full-screen overlay that does not intercept clicks (a pointer-passthrough
        helper window, e.g. a remote-control agent's non-interactive layer)
        never appears here. This is the authoritative answer to "is this point
        occluded"; CGWindowList geometry alone is not.

        Returns ``{"pid", "window_number", "handle"}`` when the hit resolves to
        a concrete window, ``{"pid", "window_number": None}`` when the owner is
        known but carries no CGWindowID (system UI, e.g. menu bar), or ``None``
        when the hit test is unavailable (permission, no element) — callers must
        treat ``None`` as unknown, never as proof of occlusion.

        Not cached: a point's owner can change between actions, and a stale
        hit test would silently authorize a click on a different window.
        """
        return self._run_hit_test(int(x), int(y))

    def _run_hit_test(self, x: int, y: int) -> dict | None:
        import subprocess
        import tempfile
        from pathlib import Path

        script = r'''
import Foundation
import ApplicationServices
@_silgen_name("_AXUIElementGetWindow")
func _AXW(_ e: AXUIElement, _ out: UnsafeMutablePointer<UInt32>) -> AXError
let a = CommandLine.arguments
guard a.count >= 3, let x = Double(a[1]), let y = Double(a[2]) else {
    print("{}"); exit(2)
}
var el: AXUIElement?
if AXUIElementCopyElementAtPosition(AXUIElementCreateSystemWide(),
        Float(x), Float(y), &el) != .success || el == nil {
    print("{\"unavailable\":true}"); exit(0)
}
var pid: pid_t = 0
_ = AXUIElementGetPid(el!, &pid)
var wid: UInt32 = 0
let rc = _AXW(el!, &wid)
let ok = (rc == .success && wid != 0)
let out: [String: Any] = ["pid": Int(pid), "wid": ok ? Int(wid) : 0]
if let data = try? JSONSerialization.data(withJSONObject: out) {
    FileHandle.standardOutput.write(data)
}
print("")
'''
        path = Path(tempfile.gettempdir()) / f"_edr_hit_{os.getpid()}_{x}_{y}.swift"
        try:
            path.write_text(script)
            cp = subprocess.run(["/usr/bin/swift", str(path), str(x), str(y)],
                                capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            return None
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        try:
            data = json.loads(cp.stdout.strip() or "{}")
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict) or data.get("unavailable"):
            return None
        pid = data.get("pid")
        if not isinstance(pid, int) or pid <= 0:
            return None
        wid = data.get("wid")
        if isinstance(wid, int) and wid > 0:
            return {"pid": pid, "window_number": wid, "handle": wid}
        return {"pid": pid, "window_number": None, "handle": None}

    def _guarded_pointer(self, action: str, points: tuple[tuple[int, int], ...]) -> dict | None:
        """Require a unique CGWindowID and front-to-back point ownership."""
        verified = self.verify_window_lock(activate=False)
        if not verified.get("ok"):
            return {"ok": False, "code": "input_desktop_unavailable",
                    "error": "window foreground is not verifiable"}
        lock = self.get_window_lock().get("lock") or {}
        snapshot = lock.get("snapshot") or {}
        handle = lock.get("handle") or snapshot.get("handle")
        pid = lock.get("pid") or snapshot.get("pid")
        rectangle = snapshot.get("rectangle")
        if handle is None or pid is None or not isinstance(rectangle, dict):
            return {"ok": False, "code": "pointer_capability_unavailable",
                    "error": "locked window has no unique CGWindowID/rectangle"}
        windows = self._list_windows_cg()
        target = [w for w in windows if w.get("handle") == handle and w.get("pid") == pid]
        if len(target) != 1 or target[0].get("rectangle") != rectangle:
            return {"ok": False, "code": "observation_stale",
                    "error": "locked CG window changed"}
        # Desktop chrome (Dock/loginwindow) registers a desktop-spanning
        # CGWindowList entry for Spaces/Exposé hit-testing that is not painted
        # over app content. `_locked_window_visible_state` already exempts it;
        # the pointer guard must use the same policy or every click on a visible
        # window reads as occluded by the Dock layer.
        chrome_pids = self._desktop_chrome_pids()
        for x, y in points:
            owners = []
            for window in windows:
                rect = window.get("rectangle")
                if not isinstance(rect, dict):
                    continue
                if (rect["x"] <= x < rect["x"] + rect["w"] and
                    rect["y"] <= y < rect["y"] + rect["h"]):
                    if window.get("pid") in chrome_pids:
                        continue
                    owners.append(window)
            if owners and owners[0].get("handle") == handle:
                continue
            # Geometry says another window covers the point. Confirm with a real
            # hit test: if Accessibility attributes the point back to the locked
            # window, the covering CG entry does not intercept input (pass-through)
            # and must not refuse the click. A different owner, or an
            # unresolvable hit, keeps the guard closed.
            hit = self._point_hit_test(int(x), int(y))
            if hit is not None:
                if hit.get("handle") is not None and hit.get("handle") == handle:
                    continue
                if hit.get("handle") is None and hit.get("pid") == pid:
                    continue
            if not owners:
                return {"ok": False, "code": "pointer_target_occluded",
                        "error": "pointer point is outside or covered by another CG window",
                        "hit_test": hit}
            return {"ok": False, "code": "pointer_target_occluded",
                    "error": "pointer point is outside or covered by another CG window",
                    "cover": {k: owners[0].get(k) for k in
                              ("app_name", "pid", "handle", "rectangle")},
                    "hit_test": hit}
        return None

    def click_at(self, x: int, y: int, expected_process_name: Optional[str] = None) -> dict:
        """
        Click at absolute screen coordinates (x, y).

        By default this is a DRY RUN — the click is not actually performed.
        Real coordinate clicks can move the mouse, dismiss dialogs, hit
        the wrong target if the user has been editing the screen, and
        are impossible to undo. The first phase of the macOS backend
        is capability plumbing; the second phase (app-specific
        workflows) can opt in to real clicks by setting the
        EDR_WD_ALLOW_REAL_CLICKS=1 environment variable on the target
        server, OR by passing dry_run=False from a controlled caller.

        Tries `cliclick` first (small CLI; install via
        `brew install cliclick`). Falls back to AppleScript-driven
        click via System Events.

        Note: AppleScript click at {x, y} interprets the coordinates as
        window-relative in some contexts. We use System Events'
        "click at" which is screen-absolute on a 1-pt coordinate
        system; this matches the units used by screencapture on a
        non-Retina display and by PyAutoGUI on macOS in default
        configuration. If the target Mac has a Retina display,
        callers should divide pixel coordinates by 2 before passing
        in (or set their capture/click DPI explicitly).
        """
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        import os as _os
        allow_real = _os.environ.get("EDR_WD_ALLOW_REAL_CLICKS", "0") == "1"
        if not allow_real:
            return {
                "ok": True,
                "method": "dry_run",
                "x": x,
                "y": y,
                "note": (
                    "click_at is in dry-run mode. Real clicks are disabled "
                    "until EDR_WD_ALLOW_REAL_CLICKS=1 is set on the target. "
                    "This is the macOS backend's default for safety — see "
                    "SKILL.md / macos_accessibility docs for the rationale."
                ),
            }
        if (guard_error := self._guarded_pointer("click", ((int(x), int(y)),))) is not None:
            return guard_error
        # Try cliclick
        rc, out = _run(["cliclick", f"c:{x},{y}"], timeout=5)
        if rc == 0:
            return self._pointer_receipt(
                {"ok": True, "method": "cliclick", "x": x, "y": y},
                expected_process_name)

        # Fallback: System Events
        script = (
            'tell application "System Events"\n'
            f'  click at {{{x}, {y}}}\n'
            'end tell\n'
        )
        rc2, out2 = _run_osascript(script, timeout=10)
        if rc2 != 0:
            return {
                "ok": False,
                "stage": "tool_missing",
                "tool": "cliclick" if rc != 0 else None,
                "error": (
                    f"click_at failed: cliclick rc={rc} ({out.strip()}); "
                    f"osascript rc={rc2} ({out2.strip()}). "
                    "Install cliclick (`brew install cliclick`) or grant "
                    "Accessibility permission to the running process."
                ),
            }
        return self._pointer_receipt(
            {"ok": True, "method": "osascript", "x": x, "y": y},
            expected_process_name)

    def _pointer_receipt(self, payload: dict,
                        expected_process_name: Optional[str] = None) -> dict:
        """Attach the D93 honest verification layer to a REAL pointer dispatch.

        A successful `cliclick`/`osascript` return proves only that the event
        was handed to the OS (dispatched) — it cannot tell "landed now" from
        "landed 24s later after the app resumed" (evidence/round50 E4c) from
        "landed on the wrong window".  Business assertions live in the
        replay/assertion layer; the receipt must not pretend to them.  What the
        backend CAN check cheaply is reachability: is the locked window
        frontmost and on-screen at the moment of dispatch?  A degraded
        frontmost query is treated as unknown, never as a dispatch failure.
        No automatic retry of an unknown-effect click is implied or performed.
        """
        state = self._frontmost_window_state()
        lock = getattr(self, "_window_lock", None)
        if not isinstance(state, dict) or not state.get("ok") \
                or not state.get("process_name"):
            payload["verification"] = "unverified"
            # Explicit stable code (P0.3): code_for() passes an explicit
            # stable `code` through, so the normalized envelope reads
            # verification_unavailable instead of masquerading as plain ok.
            payload["code"] = "verification_unavailable"
            payload["verification_note"] = (
                "frontmost probe unavailable; effect unknown")
            return payload
        lock_process = (lock or {}).get("process_name") \
            if isinstance(lock, dict) else None
        # 第九轮 P2-5: 回执身份阶梯,严格优先。区分四件事,绝不合并:
        #   ① 派发返回     —— ok / event_dispatched(不是本字段)
        #   ② 观察到前台进程 —— observed{} + 下列 verification(读到谁在前台)
        #   ③ 锁定窗口身份匹配 —— 仅 locked_identity_observed 证明到**窗**
        #   ④ 业务效果通过   —— 断言层,不是回执
        # 进程**名**相同不能替代 PID 或窗口身份(name_ok 已删除);提示文字
        # 只如实记录当时谁在前台,**不**断言事件去了哪个进程。
        is_lock_dict = isinstance(lock, dict)
        lock_pid = lock.get("pid") if is_lock_dict else None
        state_pid = state.get("pid")
        same_pid = (lock_pid is not None and state_pid is not None
                    and state_pid == lock_pid)
        payload["observed"] = {
            "process_name": state.get("process_name"),
            "pid": state.get("pid"),
            "title": state.get("title"),
        }
        lock_handle = lock.get("handle") if is_lock_dict else None
        state_handle = state.get("handle")
        window_identity_matched = (
            lock_handle is not None
            and state_handle is not None
            and state_handle == lock_handle)
        if same_pid and window_identity_matched:
            # ③ 锁定窗口身份匹配:前台 CG 窗就是锁定窗(pid + CGWindowID 相符)。
            payload["verification"] = "locked_identity_observed"
            payload["verification_note"] = (
                "the frontmost CG window at dispatch matches the locked "
                "window identity (same pid + CGWindowID); reachability "
                "observed — business effect is the assertion layer's job")
        elif same_pid:
            # ② 仅同一前台**进程**;锁定窗**窗身份**未匹配(handle 不可解析
            # 或不同)——该窗是否可达**未**证明(不再冒称窗口身份相符)。
            payload["verification"] = "frontmost_pid_observed"
            payload["verification_note"] = (
                "the same process was frontmost at dispatch, but the locked "
                "window's identity was NOT matched — reachability of that "
                "window is unproven")
        else:
            # ②/③ 前台进程与锁定进程不同:如实记录当时谁在前台,
            # **不**断言事件去了哪个进程。
            payload["verification"] = "frontmost_mismatch"
            payload["code"] = "verification_unavailable"
            payload["verification_note"] = (
                "the locked process was not frontmost at dispatch; the "
                f"frontmost process at that instant was "
                f"{state.get('process_name')!r} — where the input event "
                "actually landed is unverified")
        return payload

    def double_click_at(self, x: int, y: int, expected_process_name: Optional[str] = None) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        if not _allow_real_mouse_actions():
            return {
                "ok": True,
                "method": "dry_run",
                "x": int(x),
                "y": int(y),
                "note": "double_click_at is in dry-run mode; set EDR_WD_ALLOW_REAL_CLICKS=1 to enable real clicks.",
            }
        if (guard_error := self._guarded_pointer("double_click", ((int(x), int(y)),))) is not None:
            return guard_error
        try:
            pyautogui.doubleClick(int(x), int(y), button="left")
            return {"ok": True, "method": "pyautogui.doubleClick", "x": int(x), "y": int(y)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def right_click_at(self, x: int, y: int, expected_process_name: Optional[str] = None) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        if not _allow_real_mouse_actions():
            return {
                "ok": True,
                "method": "dry_run",
                "x": int(x),
                "y": int(y),
                "note": "right_click_at is in dry-run mode; set EDR_WD_ALLOW_REAL_CLICKS=1 to enable real clicks.",
            }
        if (guard_error := self._guarded_pointer("right_click", ((int(x), int(y)),))) is not None:
            return guard_error
        try:
            pyautogui.rightClick(int(x), int(y))
            return {"ok": True, "method": "pyautogui.rightClick", "x": int(x), "y": int(y)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def middle_click_at(self, x: int, y: int, expected_process_name: Optional[str] = None) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        if not _allow_real_mouse_actions():
            return {
                "ok": True,
                "method": "dry_run",
                "x": int(x),
                "y": int(y),
                "note": "middle_click_at is in dry-run mode; set EDR_WD_ALLOW_REAL_CLICKS=1 to enable real clicks.",
            }
        if (guard_error := self._guarded_pointer("middle_click", ((int(x), int(y)),))) is not None:
            return guard_error
        try:
            pyautogui.middleClick(int(x), int(y))
            return {"ok": True, "method": "pyautogui.middleClick", "x": int(x), "y": int(y)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def hover_at(self, x: int, y: int) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if not _allow_real_mouse_actions():
            return {
                "ok": True,
                "method": "dry_run",
                "x": int(x),
                "y": int(y),
                "note": "hover_at is in dry-run mode; set EDR_WD_ALLOW_REAL_CLICKS=1 to enable real mouse movement.",
            }
        if (guard_error := self._guarded_pointer("hover", ((int(x), int(y)),))) is not None:
            return guard_error
        try:
            pyautogui.moveTo(int(x), int(y))
            return {"ok": True, "method": "pyautogui.moveTo", "x": int(x), "y": int(y)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def drag(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.25) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if not _allow_real_mouse_actions():
            return {
                "ok": True,
                "method": "dry_run",
                "start": {"x": int(x1), "y": int(y1)},
                "end": {"x": int(x2), "y": int(y2)},
                "duration": float(duration),
                "note": "drag is in dry-run mode; set EDR_WD_ALLOW_REAL_CLICKS=1 to enable real drags.",
            }
        path = tuple((round(x1 + (x2 - x1) * i / 4),
                      round(y1 + (y2 - y1) * i / 4)) for i in range(5))
        if (guard_error := self._guarded_pointer("drag", path)) is not None:
            return guard_error
        try:
            pyautogui.moveTo(int(x1), int(y1))
            pyautogui.dragTo(int(x2), int(y2), duration=float(duration), button="left")
            return {
                "ok": True,
                "method": "pyautogui.dragTo",
                "start": {"x": int(x1), "y": int(y1)},
                "end": {"x": int(x2), "y": int(y2)},
                "duration": float(duration),
            }
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def scroll(self, clicks: int, x: Optional[int] = None, y: Optional[int] = None) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if not _allow_real_mouse_actions():
            payload = {
                "ok": True,
                "method": "dry_run",
                "clicks": int(clicks),
                "note": "scroll is in dry-run mode; set EDR_WD_ALLOW_REAL_CLICKS=1 to enable real scrolling.",
            }
            if x is not None and y is not None:
                payload["point"] = {"x": int(x), "y": int(y)}
            return payload
        if x is None or y is None:
            return {"ok": False, "code": "pointer_target_mismatch",
                    "error": "scroll requires an explicit point"}
        if (guard_error := self._guarded_pointer("scroll", ((int(x), int(y)),))) is not None:
            return guard_error
        try:
            if x is not None and y is not None:
                pyautogui.moveTo(int(x), int(y))
            pyautogui.scroll(int(clicks))
            payload = {"ok": True, "method": "pyautogui.scroll", "clicks": int(clicks)}
            if x is not None and y is not None:
                payload["point"] = {"x": int(x), "y": int(y)}
            return payload
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── Connect-required ──────────────────────────────────────────────────────

    def connect(
        self,
        title_re: Optional[str] = None,
        process_name: Optional[str] = None,
        pid: Optional[int] = None,
        app_name: Optional[str] = None,
        bundle_id: Optional[str] = None,
        timeout: float = 10.0,
        auto_activate: bool = False,
    ) -> dict:
        """
        Connect to a macOS app. We treat "connect" as: identify the
        target app + bring it to the foreground + record its pid for
        later status() calls.

        Matchers (first one wins):
          pid, bundle_id, process_name, app_name, title_re
        """
        # connect rebinds the session to a new window; a lock left by a
        # previous session (crash recovery, caller abandoned after lock_window)
        # belongs to the old identity and must not survive the rebind.  With no
        # lock present, pointer injection is fail-closed at the guard boundary,
        # so clearing here never widens authorization.  A failed connect
        # attempt restores the lock — only a real rebind drops it.
        released = getattr(self, "_window_lock", None)
        if released is not None:
            self._window_lock = None
        try:
            result = self._connect_dispatch(
                title_re=title_re, process_name=process_name, pid=pid,
                app_name=app_name, bundle_id=bundle_id, timeout=timeout,
                auto_activate=auto_activate,
            )
        except BaseException:
            if released is not None:
                self._window_lock = released
            raise
        if released is None:
            return result
        if result.get("ok") is True:
            result["released_window_lock"] = {
                key: released.get(key) for key in ("handle", "pid", "title_re", "process_name")
            }
        else:
            self._window_lock = released
        return result

    def _connect_dispatch(
        self,
        title_re: Optional[str] = None,
        process_name: Optional[str] = None,
        pid: Optional[int] = None,
        app_name: Optional[str] = None,
        bundle_id: Optional[str] = None,
        timeout: float = 10.0,
        auto_activate: bool = False,
    ) -> dict:
        """Original connect dispatch, extracted unchanged."""
        if pid:
            listed = self.list_windows()
            if not listed.get("ok"):
                return {"ok": False, "code": "window_identity_unavailable",
                        "error": listed.get("error") or "window enumeration failed"}
            matches = [window for window in listed.get("windows", ())
                       if window.get("pid") == pid]
            if title_re:
                try:
                    matches = [window for window in matches if re.search(
                        title_re, str(window.get("window_title") or ""))]
                except re.error:
                    return {"ok": False, "code": "window_selector_invalid"}
            if len(matches) != 1:
                return {"ok": False,
                        "code": "window_identity_ambiguous" if matches else "window_identity_unavailable"}
            matched = matches[0]
            self._connected_pid = pid
            self._connected_app = app_name or process_name or matched.get("app_name")
            self._connected_window_snapshot = {
                "pid": pid,
                "title": matched.get("window_title") or "",
                "owner": process_name or app_name or matched.get("app_name") or "",
                "rectangle": matched.get("rectangle"),
                "handle": matched.get("handle"),
            }
            self._connected_app_instance = _MacOSConnectedApp(self)
            return {"ok": True, "matched": "pid", "pid": pid}

        if bundle_id:
            r = self.activate_app(bundle_id=bundle_id)
            if not r["ok"]:
                return r
            resolved_pid = r.get("pid") or self._pid_for_bundle(bundle_id)
            if not resolved_pid:
                return {"ok": False, "code": "window_identity_unavailable"}
            connected = self.connect(pid=resolved_pid, title_re=title_re,
                                     app_name=app_name)
            if connected.get("ok"):
                connected["matched"] = "bundle_id"
            return connected

        if process_name:
            r = self.is_window_open(
                process_name=process_name,
                title_re=title_re,
            )
            if not r.get("found"):
                if auto_activate:
                    act = self.activate_app(app_name=process_name)
                    if not act["ok"]:
                        return {"ok": False, "error": f"connect: process not visible and activate failed: {act.get('error')}"}
                    # Re-check after activate
                    r = self.is_window_open(process_name=process_name, title_re=title_re)
                    if not r.get("found"):
                        return {"ok": False, "error": f"connect: no visible window for {process_name} after activate"}
                else:
                    return {"ok": False, "error": f"connect: no visible window for {process_name}"}
            first_window = r["windows"][0]
            self._connected_pid = first_window.get("pid") or self._pid_for_app(process_name)
            if not self._connected_pid:
                return {
                    "ok": False,
                    "error": f"connect: visible window found for {process_name}, but pid could not be resolved",
                }
            self._connected_app = process_name
            self._connected_window_snapshot = {
                "pid": self._connected_pid,
                "title": first_window.get("window_title", ""),
                "owner": first_window.get("app_name", process_name),
                "rectangle": first_window.get("rectangle"),
                "handle": first_window.get("handle"),
            }
            self._connected_app_instance = _MacOSConnectedApp(self)
            return {"ok": True, "matched": "process_name", "pid": self._connected_pid}

        if app_name:
            r = self.activate_app(app_name=app_name)
            if not r["ok"]:
                return r
            resolved_pid = r.get("pid") or self._pid_for_app(app_name)
            if not resolved_pid:
                return {"ok": False, "code": "window_identity_unavailable"}
            connected = self.connect(pid=resolved_pid, title_re=title_re,
                                     app_name=app_name)
            if connected.get("ok"):
                connected["matched"] = "app_name"
            return connected

        if title_re:
            r = self.is_window_open(title_re=title_re)
            if not r.get("found"):
                return {"ok": False, "error": f"connect: no window matching {title_re!r}"}
            if len(r["windows"]) != 1:
                return {"ok": False, "code": "window_identity_ambiguous"}
            w = r["windows"][0]
            self._connected_pid = w["pid"]
            self._connected_app = w["app_name"]
            self._connected_window_snapshot = {
                "pid": w["pid"],
                "title": w.get("window_title", title_re or ""),
                "owner": w.get("app_name", ""),
                "rectangle": w.get("rectangle"),
                "handle": w.get("handle"),
            }
            self._connected_app_instance = _MacOSConnectedApp(self)
            return {"ok": True, "matched": "title_re", "pid": self._connected_pid}

        return {"ok": False, "error": "connect: must specify pid, bundle_id, process_name, app_name, or title_re"}

    def connect_window_identity(self, handle: int, pid: Optional[int] = None) -> dict:
        """Bind a CGWindowNumber, never a same-title sibling."""
        listed = self.list_windows()
        if not listed.get("ok"):
            return {"ok": False, "code": "window_identity_unavailable",
                    "error": listed.get("error") or "window enumeration failed"}
        matches = [window for window in listed.get("windows", ())
                   if window.get("handle") == handle
                   and (pid is None or window.get("pid") == pid)]
        if len(matches) != 1:
            return {"ok": False, "code": "window_identity_ambiguous" if matches else
                    "window_identity_unavailable"}
        matched = matches[0]
        self._connected_pid = matched.get("pid")
        self._connected_app = matched.get("app_name")
        self._connected_window_snapshot = {
            "pid": matched.get("pid"),
            "title": matched.get("window_title") or "",
            "owner": matched.get("app_name") or "",
            "rectangle": matched.get("rectangle"),
            "handle": handle,
        }
        self._connected_app_instance = _MacOSConnectedApp(self)
        return {"ok": True, "matched": "window_identity", "handle": handle,
                "pid": self._connected_pid}

    def _connected_process_name(self) -> Optional[str]:
        app_name = getattr(self, "_connected_app", None)
        if isinstance(app_name, str) and app_name.strip():
            return app_name.strip()
        snapshot = getattr(self, "_connected_window_snapshot", None)
        if isinstance(snapshot, dict):
            owner = snapshot.get("owner")
            if isinstance(owner, str) and owner.strip():
                return owner.strip()
        return None

    def _escape_applescript_string(self, value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    def _ax_tree_script(self, process_name: str, max_depth: int) -> str:
        process_name = self._escape_applescript_string(process_name)
        max_depth = max(0, int(max_depth))
        pid = getattr(self, "_connected_pid", None)
        process_ref = (f"(first application process whose unix id is {pid})"
                       if type(pid) is int and pid > 0 else f'process "{process_name}"')
        return f'''
on cleanText(v)
    if v is missing value then return ""
    try
        set s to v as text
    on error
        set s to ""
    end try
    set AppleScript's text item delimiters to tab
    set parts to text items of s
    set AppleScript's text item delimiters to " "
    set s to parts as text
    set AppleScript's text item delimiters to linefeed
    set parts to text items of s
    set AppleScript's text item delimiters to " "
    set s to parts as text
    set AppleScript's text item delimiters to ""
    return s
end cleanText

on boolText(e, propName)
    -- System Events resolves element properties only inside its own tell
    -- block. Reading `enabled of e` outside it raises -1728 ("cannot make
    -- ... into type specifier"), the handler swallows that and every
    -- control reports "unknown" -- which _parse_ax_tree_lines maps to
    -- is_enabled=True. Wrap the read (D100).
    try
        tell application "System Events"
            if propName is "enabled" then
                if enabled of e then return "true"
                return "false"
            end if
        end tell
    on error
    end try
    return "unknown"
end boolText

on describeElement(e, depth, pathText, controlId, windowName)
    set roleText to ""
    set subroleText to ""
    set titleText to ""
    set descText to ""
    set valueText to ""
    try
        tell application "System Events" to set roleText to my cleanText(value of attribute "AXRole" of e)
    end try
    try
        tell application "System Events" to set subroleText to my cleanText(value of attribute "AXSubrole" of e)
    end try
    try
        set titleText to cleanText(name of e)
    end try
    try
        set descText to cleanText(description of e)
    end try
    -- Secure text values must never cross the source boundary.  The role is
    -- resolved first, so skip AXValue entirely for password fields.
    if roleText is not "" and roleText does not contain "SecureTextField" and roleText does not contain "Password" and subroleText does not contain "SecureTextField" and subroleText does not contain "Password" then
        try
            tell application "System Events" to set valueText to my cleanText(value of attribute "AXValue" of e)
        end try
    end if
    set identifierText to ""
    try
        tell application "System Events" to set identifierText to my cleanText(value of attribute "AXIdentifier" of e)
    end try
    set enabledText to boolText(e, "enabled")
    set focusedText to "unknown"
    try
        if focused of e then
            set focusedText to "true"
        else
            set focusedText to "false"
        end if
    end try
    set visibleText to "unknown"
    try
        tell application "System Events"
            set axVisible to value of attribute "AXVisible" of e
            if axVisible is true then set visibleText to "true"
            if axVisible is false then set visibleText to "false"
        end tell
    end try
    set selectedText to "unknown"
    try
        if selected of e then
            set selectedText to "true"
        else
            set selectedText to "false"
        end if
    end try
    set xText to ""
    set yText to ""
    set wText to ""
    set hText to ""
    -- Qt panel windows (e.g. HiSecEndpointAgent) reject `position/size of
    -- <item specifier>` resolved outside a System Events tell with -1700,
    -- while an explicit tell reads them fine. Without this wrapper the AX
    -- root loses its rectangle and dump_tree cannot bind the tree to the
    -- connected CG window (window_control_scope_unavailable).
    try
        tell application "System Events"
            set posValue to position of e
            set xText to (item 1 of posValue) as text
            set yText to (item 2 of posValue) as text
        end tell
    end try
    try
        tell application "System Events"
            set sizeValue to size of e
            set wText to (item 1 of sizeValue) as text
            set hText to (item 2 of sizeValue) as text
        end tell
    end try
    return (controlId as text) & tab & (depth as text) & tab & cleanText(windowName) & tab & roleText & tab & subroleText & tab & titleText & tab & descText & tab & valueText & tab & identifierText & tab & enabledText & tab & xText & tab & yText & tab & wText & tab & hText & tab & focusedText & tab & selectedText & tab & pathText & tab & visibleText
end describeElement

on walkElement(e, depth, pathText, windowName)
    global outText
    global nextId
    global depthLimit
    set myId to nextId
    set nextId to nextId + 1
    set outText to outText & describeElement(e, depth, pathText, myId, windowName) & linefeed
    if depth >= depthLimit then return
    try
        tell application "System Events" to set kids to UI elements of e
        set childIndex to 1
        repeat with childElement in kids
            set childDepth to depth + 1
            set childPath to pathText & "." & (childIndex as text)
            my walkElement(childElement, childDepth, childPath, windowName)
            set childIndex to childIndex + 1
        end repeat
    end try
end walkElement

global outText
global nextId
global depthLimit
set outText to ""
set nextId to 1
set depthLimit to {max_depth}

tell application "System Events"
    tell {process_ref}
        -- Deliberately does NOT set `frontmost`. Enumerating the
        -- accessibility tree is a read; raising the window is a side effect
        -- on the user's desktop. Recording captures evidence after every
        -- step, and each capture enumerates protected controls, so this
        -- line yanked the target window to the front on every recorded
        -- action while the user was working in another window.
        set windowIndex to 1
        repeat with win in windows
            set winName to ""
            try
                set winName to my cleanText(name of win)
            end try
            my walkElement(win, 0, "w" & (windowIndex as text), winName)
            set windowIndex to windowIndex + 1
        end repeat
    end tell
end tell
return outText
'''

    def _parse_ax_tree_lines(self, output: str) -> list[dict]:
        def _ax_bool(value: str) -> Optional[bool]:
            value = (value or "").strip().lower()
            if value == "true":
                return True
            if value == "false":
                return False
            return None

        controls: list[dict] = []
        for raw in output.splitlines():
            if not raw.strip():
                continue
            parts = raw.split("\t")
            if len(parts) < 17:
                continue
            def _int_or_none(value: str) -> Optional[int]:
                try:
                    if value == "":
                        return None
                    return int(float(value))
                except ValueError:
                    return None
            control_id = _int_or_none(parts[0])
            depth = _int_or_none(parts[1]) or 0
            x = _int_or_none(parts[10])
            y = _int_or_none(parts[11])
            w = _int_or_none(parts[12])
            h = _int_or_none(parts[13])
            rect = None
            if x is not None and y is not None and w is not None and h is not None:
                rect = {"x": x, "y": y, "w": w, "h": h}
            enabled_value = parts[9].strip().lower()
            role_value = parts[3]
            subrole_value = parts[4]
            protected = (
                "securetextfield" in role_value.lower()
                or "securetextfield" in subrole_value.lower()
                or "password" in role_value.lower()
                or "password" in subrole_value.lower()
            )
            safe_value = "" if protected else parts[7]
            role_lower = role_value.lower()
            checked = None
            if "checkbox" in role_lower or "radiobutton" in role_lower:
                normalized_value = safe_value.strip().lower()
                if normalized_value in {"1", "true", "yes", "on", "checked"}:
                    checked = True
                elif normalized_value in {"0", "false", "no", "off", "unchecked"}:
                    checked = False
            controls.append({
                "control_id": control_id,
                "depth": depth,
                "window_title": parts[2],
                "role": parts[3],
                "class_name": parts[3],
                "subrole": parts[4],
                "title": parts[5],
                "text": parts[5] or parts[6] or safe_value,
                "description": parts[6],
                "value": safe_value,
                "automation_id": parts[8],
                "identifier": parts[8],
                # "unknown" must stay undetermined: collapsing it to True
                # (the old `!= "false"`) claimed every control was enabled
                # when the AX read failed, and collapsing it to False on
                # focused/selected likewise invented a value the tree never
                # returned. A caller that needs a hard bool treats None as
                # "not proven enabled" (D100).
                "is_enabled": (
                    True if enabled_value == "true"
                    else False if enabled_value == "false" else None
                ),
                "read_gap": not parts[8] and rect is None,
                "is_visible": _ax_bool(parts[17]) if len(parts) > 17 else None,
                "rectangle": rect,
                "focused": _ax_bool(parts[14]),
                "selected": _ax_bool(parts[15]),
                "checked": checked,
                "path": parts[16],
                "protected": protected,
            })
        return controls

    def _scope_ax_controls_to_connected_window(
        self, controls: list[dict],
    ) -> tuple[Optional[dict], list[dict]]:
        """Bind AX's per-process tree to one verified CG window by geometry."""
        snapshot = getattr(self, "_connected_window_snapshot", None)
        if not isinstance(snapshot, dict):
            return None, controls
        if not self._refresh_connected_window_rectangle():
            return {"ok": False, "code": "window_control_scope_unavailable",
                    "error": "connected window has no verified CG rectangle"}, []
        rect = snapshot.get("rectangle")
        if not isinstance(rect, dict):
            return {"ok": False, "code": "window_control_scope_unavailable",
                    "error": "connected window has no CG rectangle"}, []
        expected = (int(rect["x"]), int(rect["y"]),
                    int(rect["x"]) + int(rect["w"]),
                    int(rect["y"]) + int(rect["h"]))
        matches = []
        for root in controls:
            if root.get("depth") != 0 or not re.fullmatch(r"w\d+", str(root.get("path") or "")):
                continue
            root_title = root.get("window_title") or root.get("title")
            if (snapshot.get("title") and root_title and root_title != "missing value"
                    and snapshot["title"] != root_title):
                continue
            ax_rect = root.get("rectangle")
            if not isinstance(ax_rect, dict):
                continue
            actual = (int(ax_rect["x"]), int(ax_rect["y"]),
                      int(ax_rect["x"]) + int(ax_rect["w"]),
                      int(ax_rect["y"]) + int(ax_rect["h"]))
            overlap_w = max(0, min(expected[2], actual[2]) - max(expected[0], actual[0]))
            overlap_h = max(0, min(expected[3], actual[3]) - max(expected[1], actual[1]))
            overlap = overlap_w * overlap_h
            expected_area = (expected[2] - expected[0]) * (expected[3] - expected[1])
            actual_area = (actual[2] - actual[0]) * (actual[3] - actual[1])
            union = expected_area + actual_area - overlap
            if (expected_area > 0 and actual_area > 0 and union > 0
                    and overlap / union >= 0.85
                    and all(abs(a - b) <= 32 for a, b in zip(expected, actual))):
                matches.append(str(root["path"]))
        if len(matches) != 1:
            return {"ok": False, "code": "window_control_scope_ambiguous" if matches
                    else "window_control_scope_unavailable",
                    "error": "AX tree cannot be bound to exactly one connected CG window"}, []
        prefix = matches[0] + "."
        scoped = [control for control in controls
                  if control.get("path") == matches[0]
                  or str(control.get("path") or "").startswith(prefix)]
        return None, scoped

    def _load_ax_controls(
        self,
        window_title_re: Optional[str] = None,
        max_depth: int = 10,
    ) -> tuple[Optional[dict], list[dict]]:
        process_name = self._connected_process_name()
        if not process_name:
            return {"ok": False, "error": "Not connected"}, []

        rc, out = _run_osascript(self._ax_tree_script(process_name, max_depth), timeout=20)
        if rc != 0:
            return {
                "ok": False,
                "error": (
                    f"AX tree enumeration failed for {process_name!r} (rc={rc}): {out.strip()}. "
                    "Check Accessibility permission for the MCP server process."
                ),
            }, []

        err, controls = self._scope_ax_controls_to_connected_window(
            self._parse_ax_tree_lines(out)
        )
        if err:
            return err, []
        if window_title_re:
            try:
                rx = re.compile(window_title_re)
                controls = [c for c in controls if rx.search(c.get("window_title") or "")]
            except re.error as e:
                return {"ok": False, "error": f"invalid window_title_re: {e}"}, []

        return None, controls

    def _selector_match_score(
        self,
        control: dict,
        *,
        control_id: Optional[int] = None,
        text: Optional[str] = None,
        class_name: Optional[str] = None,
        parent_text: Optional[str] = None,
        automation_id: Optional[str] = None,
        auto_id_contains: Optional[str] = None,
        auto_id_suffix: Optional[str] = None,
        parent_of: Optional[str] = None,
        control_type: Optional[str] = None,
    ) -> int:
        score = 0
        haystack = " ".join(str(control.get(k) or "") for k in ("title", "text", "description", "value"))
        role = str(control.get("role") or "")
        identifier = str(control.get("automation_id") or "")

        if control_id is not None:
            if control.get("control_id") != control_id:
                return -1
            score += 1000
        if automation_id:
            if identifier != automation_id:
                return -1
            score += 900
        if auto_id_contains:
            if auto_id_contains not in identifier:
                return -1
            score += 650
        if auto_id_suffix:
            if not identifier.endswith(auto_id_suffix):
                return -1
            score += 650
        if class_name:
            if role != class_name and class_name.lower() not in role.lower():
                return -1
            score += 300
        if control_type:
            if control_type.lower() not in role.lower():
                return -1
            score += 300
        if text:
            if text == control.get("title") or text == control.get("text"):
                score += 500
            elif text in haystack:
                score += 250
            else:
                try:
                    if re.search(text, haystack):
                        score += 200
                    else:
                        return -1
                except re.error:
                    return -1
        if parent_text:
            if parent_text not in str(control.get("path") or "") and parent_text not in haystack:
                return -1
            score += 50
        if parent_of:
            if parent_of not in haystack:
                return -1
            score += 50
        if score == 0:
            return -1
        rect = control.get("rectangle")
        if isinstance(rect, dict) and rect.get("w", 0) and rect.get("h", 0):
            score += 25
        if control.get("is_enabled"):
            score += 10
        return score

    def _find_ax_control(self, **selector) -> tuple[Optional[dict], Optional[dict]]:
        max_depth = int(selector.pop("max_depth", 10) or 10)
        err, controls = self._load_ax_controls(max_depth=max_depth)
        if err:
            return err, None
        scored = []
        for control in controls:
            score = self._selector_match_score(control, **selector)
            if score >= 0:
                scored.append((score, control))
        if not scored:
            return {
                "ok": False,
                "error": "No macOS AX control matched selector",
                "selector": {k: v for k, v in selector.items() if v is not None},
                "control_count": len(controls),
            }, None
        scored.sort(key=lambda item: item[0], reverse=True)
        winners = [item for score, item in scored if score == scored[0][0]]
        if len(winners) != 1:
            return {"ok": False, "code": "control_ambiguous",
                    "error": "Several AX controls matched equally",
                    "candidates": [{"control_id": c.get("control_id"), "path": c.get("path")}
                                   for c in winners]}, None
        return None, winners[0]

    def recorder_ui_rectangles(self) -> Optional[list]:
        """Screen rects of the recorder's own always-on-top windows.

        Evidence capture masks these out of every stored frame. Answering it
        from `list_windows()` costs 5.3 s per call — measured — because that
        enumerates every window on the system through AppleScript, and this
        runs after every recorded step. The window server answers the same
        question in milliseconds.

        Returns None when CoreGraphics is unavailable so the caller falls
        back rather than silently skipping the mask.
        """
        try:
            import Quartz
        except Exception:
            return None
        try:
            listing = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly
                | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID,
            ) or []
        except Exception:
            return None
        found = []
        for item in listing:
            if "[recorder_ui=true]" not in str(item.get("kCGWindowName") or ""):
                continue
            bounds = item.get("kCGWindowBounds") or {}
            try:
                found.append({"rectangle": {
                    "x": int(bounds["X"]), "y": int(bounds["Y"]),
                    "w": int(bounds["Width"]), "h": int(bounds["Height"]),
                }})
            except Exception:
                continue
        return found

    def protected_rectangles(self) -> Optional[list]:
        """Screen rects of secure input fields, found through native AX.

        Evidence capture runs after every recorded step and needs these to
        redact passwords before a frame is stored. Enumerating the whole tree
        through AppleScript to find them costs 18-24 s per call on a live
        target — measured — so each recorded step took about ten seconds to
        appear and the recorder looked broken. The same question answered
        through the AX APIs directly takes milliseconds.

        Returns None when native AX is unavailable, so the caller can fall
        back rather than silently skipping redaction.
        """
        pid = getattr(self, "_connected_pid", None)
        if pid is None:
            return None
        try:
            from ApplicationServices import (  # type: ignore[import-not-found]
                AXUIElementCreateApplication,
                AXUIElementCopyAttributeValue,
                AXValueGetValue,
                kAXValueCGPointType,
                kAXValueCGSizeType,
            )
        except Exception:
            return None

        def attribute(element, name):
            try:
                error, value = AXUIElementCopyAttributeValue(element, name, None)
            except Exception:
                return None
            return value if error == 0 else None

        def rect_of(element):
            position = attribute(element, "AXPosition")
            size = attribute(element, "AXSize")
            if position is None or size is None:
                return None
            try:
                ok_point, point = AXValueGetValue(position, kAXValueCGPointType, None)
                ok_size, extent = AXValueGetValue(size, kAXValueCGSizeType, None)
            except Exception:
                return None
            if not (ok_point and ok_size):
                return None
            return {
                "x": int(point.x), "y": int(point.y),
                "w": int(extent.width), "h": int(extent.height),
            }

        try:
            root = AXUIElementCreateApplication(int(pid))
        except Exception:
            return None
        # A walk that cannot read the application at all must not look like a
        # window with nothing to redact: the caller would store an unredacted
        # frame believing it was checked. Returning None makes it fall back.
        if attribute(root, "AXRole") is None:
            return None
        found: list = []
        # Bounded so a pathological tree can never stall capture the way the
        # AppleScript walk did.
        budget = 4000
        stack = [(root, 0)]
        while stack:
            if budget <= 0:
                # Ran out before finishing: the answer is incomplete, and an
                # incomplete redaction list is not a safe one.
                return None
            element, depth = stack.pop()
            budget -= 1
            if depth > 25:
                # Same reasoning as the budget: a subtree left unexamined
                # could hold the secure field this exists to find.
                return None
            role = str(attribute(element, "AXRole") or "")
            subrole = str(attribute(element, "AXSubrole") or "")
            marker = f"{role} {subrole}".lower()
            if "securetextfield" in marker or "password" in marker:
                rectangle = rect_of(element)
                if rectangle is None:
                    # Found a secure field but cannot say where it is; the
                    # caller must not proceed as though it were absent.
                    return None
                found.append({"rectangle": rectangle, "protected": True})
                continue  # never descend into a secure field
            children = attribute(element, "AXChildren") or ()
            for child in children:
                stack.append((child, depth + 1))
        return found

    def dump_tree(self, window_title_re: Optional[str] = None, max_depth: int = 10) -> dict:
        err, controls = self._load_ax_controls(window_title_re=window_title_re, max_depth=max_depth)
        if err:
            return err
        return {
            "ok": True,
            "backend": self.backend,
            "process_name": self._connected_process_name(),
            "window_title_re": window_title_re,
            "max_depth": max_depth,
            "controls": controls,
            "count": len(controls),
        }

    def _click_control_center(
        self,
        control: dict,
        *,
        x_offset: int = 0,
        y_offset: int = 0,
        expected_process_name: Optional[str] = None,
    ) -> dict:
        rect = control.get("rectangle")
        if not isinstance(rect, dict):
            return {"ok": False, "error": "matched control has no rectangle", "control": control}
        w = int(rect.get("w") or 0)
        h = int(rect.get("h") or 0)
        if w <= 0 or h <= 0:
            return {"ok": False, "error": "matched control has an empty rectangle", "control": control}
        x = int(rect.get("x") or 0) + (w // 2) + int(x_offset)
        y = int(rect.get("y") or 0) + (h // 2) + int(y_offset)
        click_result = self.click_at(x, y, expected_process_name)
        click_result["matched_control"] = control
        click_result["strategy"] = "ax_center_click"
        return click_result

    def click(
        self,
        control_id: Optional[int] = None,
        text: Optional[str] = None,
        class_name: Optional[str] = None,
        parent_text: Optional[str] = None,
        automation_id: Optional[str] = None,
        auto_id_contains: Optional[str] = None,
        auto_id_suffix: Optional[str] = None,
        parent_of: Optional[str] = None,
        control_type: Optional[str] = None,
        parent_fallback: bool = True,
        expected_process_name: Optional[str] = None,
        timeout: float = 5.0,
    ) -> dict:
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        err, control = self._find_ax_control(
            control_id=control_id,
            text=text,
            class_name=class_name,
            parent_text=parent_text,
            automation_id=automation_id,
            auto_id_contains=auto_id_contains,
            auto_id_suffix=auto_id_suffix,
            parent_of=parent_of,
            control_type=control_type,
        )
        if err:
            return err
        result = self._click_control_center(
            control, expected_process_name=expected_process_name
        )
        result.setdefault("process_name", self._connected_process_name())
        return result

    def click_target(
        self,
        control_id: Optional[int] = None,
        text: Optional[str] = None,
        class_name: Optional[str] = None,
        parent_text: Optional[str] = None,
        automation_id: Optional[str] = None,
        auto_id_contains: Optional[str] = None,
        auto_id_suffix: Optional[str] = None,
        parent_of: Optional[str] = None,
        control_type: Optional[str] = None,
        x_offset: int = 0,
        y_offset: int = 0,
        parent_fallback: bool = True,
        expected_process_name: Optional[str] = None,
        timeout: float = 5.0,
    ) -> dict:
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        err, control = self._find_ax_control(
            control_id=control_id,
            text=text,
            class_name=class_name,
            parent_text=parent_text,
            automation_id=automation_id,
            auto_id_contains=auto_id_contains,
            auto_id_suffix=auto_id_suffix,
            parent_of=parent_of,
            control_type=control_type,
        )
        if err:
            return err
        result = self._click_control_center(
            control,
            x_offset=x_offset,
            y_offset=y_offset,
            expected_process_name=expected_process_name,
        )
        result.setdefault("process_name", self._connected_process_name())
        return result

    def find_control(
        self,
        text: Optional[str] = None,
        role: Optional[str] = None,
        identifier: Optional[str] = None,
        title_re: Optional[str] = None,
        max_depth: int = 10,
    ) -> dict:
        err, controls = self._load_ax_controls(max_depth=max_depth)
        if err:
            return err
        matches = []
        title_rx = None
        if title_re:
            try:
                title_rx = re.compile(title_re)
            except re.error as e:
                return {"ok": False, "error": f"invalid title_re: {e}"}
        for control in controls:
            haystack = " ".join(str(control.get(k) or "") for k in ("title", "text", "description", "value"))
            if text and text not in haystack:
                continue
            if role and role.lower() not in str(control.get("role") or "").lower():
                continue
            if identifier and identifier != control.get("identifier"):
                continue
            if title_rx and not title_rx.search(haystack):
                continue
            matches.append(control)
        return {
            "ok": bool(matches),
            "matches": matches,
            "count": len(matches),
            "error": None if matches else "No macOS AX control matched selector",
        }

    def click_window_at(
        self,
        x: int,
        y: int,
        window_title_re: Optional[str] = None,
        expected_process_name: Optional[str] = None,
    ) -> dict:
        snapshot = getattr(self, "_connected_window_snapshot", None)
        if not isinstance(snapshot, dict) or not self._refresh_connected_window_rectangle():
            return {"ok": False, "code": "pointer_capability_unavailable",
                    "error": "window-relative coordinates require one verified CG window"}
        rect = snapshot["rectangle"]
        if not (0 <= int(x) < int(rect["w"]) and 0 <= int(y) < int(rect["h"])):
            return {"ok": False, "code": "point_outside_window",
                    "error": "window-relative point is outside the locked window"}
        return self.click_at(int(rect["x"]) + int(x), int(rect["y"]) + int(y),
                             expected_process_name)

    def type_text(
        self,
        text: str,
        control_id: Optional[int] = None,
        class_name: Optional[str] = None,
        string: Optional[str] = None,
        automation_id: Optional[str] = None,
        control_type: Optional[str] = None,
    ) -> dict:
        # 统一 backend 契约的兼容签名：接受新定位 kwargs（automation_id /
        # control_type）与 MCP legacy `string`，行为保持 v1 不支持错误。
        return {
            "ok": False,
            "error": (
                "type_text is not supported by the macos_accessibility backend "
                "in v1. Use osascript 'keystroke' from the agent, or extend "
                "this backend to drive System Events keyboard input."
            ),
        }

    def select(
        self,
        item: Optional[str] = None,
        index: Optional[int] = None,
        control_id: Optional[int] = None,
        text: Optional[str] = None,
        class_name: Optional[str] = None,
    ) -> dict:
        return {
            "ok": False,
            "error": "select is not supported by the macos_accessibility backend in v1.",
        }

    def get_text(
        self,
        control_id: Optional[int] = None,
        text: Optional[str] = None,
        class_name: Optional[str] = None,
    ) -> dict:
        if control_id is None and not text and not class_name:
            return {"ok": False, "code": "control_selector_required"}
        error, control = self._find_ax_control(control_id=control_id, text=text,
                                               class_name=class_name)
        if error:
            return error
        if control.get("protected"):
            return {"ok": False, "code": "protected_control"}
        return {"ok": True, "text": control.get("text") or control.get("title") or "",
                "control_id": control.get("control_id")}

    # ── Identity / status helpers ────────────────────────────────────────────

    @property
    def connected_app(self):
        return getattr(self, "_connected_app", None)

    @property
    def connected_app_instance(self):
        return getattr(self, "_connected_app_instance", None)

    @property
    def main_window(self):
        return getattr(self, "_connected_pid", None)

    # ── Internal helpers ────────────────────────────────────────────────────

    def _pid_for_bundle(self, bundle_id: str) -> Optional[int]:
        """Best-effort pid lookup by bundle id via osascript."""
        script = (
            'tell application "System Events"\n'
            f'  set procs to (every process whose bundle identifier is "{bundle_id}")\n'
            '  if (count of procs) is 0 then return ""\n'
            '  return unix id of (first item of procs) as string\n'
            'end tell\n'
        )
        rc, out = _run_osascript(script, timeout=5)
        if rc != 0:
            return None
        out = out.strip()
        try:
            return int(out) if out else None
        except ValueError:
            return None

    @staticmethod
    def _window_owned_by_process(window: dict, process_lc: str) -> bool:
        """Does this window belong to the named process?

        `app_name` is the *application's* name, which is not always the
        executable that owns the window: HiSec's client windows report
        "HiSecEndpoint" while the process is "EDRClient". Matching on it alone
        made a lookup for EDRClient find nothing, so connect fell through to
        the activation path and attached to a root daemon with no UI — every
        accessibility query then failed against the wrong process.
        """
        pid = window.get("process_id") or window.get("pid")
        if pid is not None:
            try:
                import psutil

                if psutil.Process(int(pid)).name().lower() == process_lc:
                    return True
            except Exception:
                pass
        return process_lc in str(window.get("app_name") or "").lower()

    def _pid_for_app(self, app_name: str) -> Optional[int]:
        """Best-effort pid lookup by application name via osascript."""
        script = (
            'tell application "System Events"\n'
            f'  set procs to (every process whose name is "{app_name}")\n'
            '  if (count of procs) is 0 then return ""\n'
            '  return unix id of (first item of procs) as string\n'
            'end tell\n'
        )
        rc, out = _run_osascript(script, timeout=5)
        if rc != 0:
            return None
        out = out.strip()
        try:
            return int(out) if out else None
        except ValueError:
            return None


def diagnose_windows() -> dict:
    """
    Probe all windows on the Mac desktop using BOTH CGWindowList and osascript,
    then cross-reference to identify discrepancies.
    Used for debugging window detection mismatches.
    """
    results = {}

    # ── Method 1: CGWindowList (used by list_windows) ─────────────────────────
    import subprocess as _subprocess, json as _json
    cg_script = (
        'use framework "CoreGraphics"\n'
        'use framework "AppKit"\n'
        'set wList to CGWindowListCopyWindowInfo(17, 0)\n'
        'set out to ""\n'
        'repeat with w in wList\n'
        '    set owner to "" & (kCGWindowOwnerName of w as string)\n'
        '    set wName to "" & (kCGWindowName of w as string)\n'
        '    set wPID to kCGWindowOwnerPID of w\n'
        '    set layer to 0\n'
        '    try\n'
        '        set layer to kCGWindowLayer of w\n'
        '    end try\n'
        '    if wName is not "" then\n'
        '        set out to out & owner & "|" & wName & "|" & (wPID as string) & "|" & (layer as string) & "\n"\n'
        '    end if\n'
        'end repeat\n'
        'return out\n'
    )
    rc1, out1 = _run(["osascript", "-e", cg_script], timeout=10)
    cg_windows = []
    if rc1 == 0:
        for line in out1.strip().split("\n"):
            if line.strip():
                parts = line.split("|")
                if len(parts) >= 4:
                    cg_windows.append({
                        "owner": parts[0],
                        "title": parts[1],
                        "pid": int(parts[2]) if parts[2].isdigit() else 0,
                        "layer": int(parts[3]) if parts[3].isdigit() else 0,
                    })
    results["cgwindowlist"] = cg_windows
    results["cgwindowlist_count"] = len(cg_windows)
    results["cgwindowlist_error"] = None if rc1 == 0 else f"rc={rc1}"

    # ── Method 2: osascript System Events (used by _hisec_window_visible) ─────
    osa_script = (
        'tell application "System Events"\n'
        '  set out to ""\n'
        '  repeat with p in (every process)\n'
        '    set pName to name of p\n'
        '    try\n'
        '      repeat with w in (every window of p)\n'
        '        set wName to name of w\n'
        '        set out to out & pName & "|" & wName & "\n"\n'
        '      end repeat\n'
        '    end try\n'
        '  end repeat\n'
        'end tell\n'
        'return out\n'
    )
    rc2, out2 = _run_osascript(osa_script, timeout=10)
    osa_windows = []
    if rc2 == 0:
        for line in out2.strip().split("\n"):
            if "|" in line:
                parts = line.split("|", 1)
                osa_windows.append({"owner": parts[0], "title": parts[1]})
    results["osascript"] = osa_windows
    results["osascript_count"] = len(osa_windows)
    results["osascript_error"] = None if rc2 == 0 else f"rc={rc2}"

    # ── Cross-reference for HiSec-related windows ─────────────────────────────
    hisec_keywords = ["hisecond", "haisec", "华为", "endpoint", "baseline"]
    results["hisec_analysis"] = []
    cg_owners = {w["owner"] for w in cg_windows}
    for w in osa_windows:
        owner = w["owner"].lower()
        title = w["title"].lower()
        matched_kw = [k for k in hisec_keywords if k in owner or k in title]
        if matched_kw:
            in_cg = w["owner"] in cg_owners
            results["hisec_analysis"].append({
                "owner": w["owner"],
                "title": w["title"],
                "matched_keywords": matched_kw,
                "seen_by_cgwindowlist": in_cg,
                "seen_by_osascript": True,
            })
    for w in cg_windows:
        owner = w["owner"].lower()
        title = w["title"].lower()
        matched_kw = [k for k in hisec_keywords if k in owner or k in title]
        if matched_kw and not any(a["owner"] == w["owner"] for a in results["hisec_analysis"]):
            results["hisec_analysis"].append({
                "owner": w["owner"],
                "title": w["title"],
                "pid": w.get("pid"),
                "layer": w.get("layer"),
                "matched_keywords": matched_kw,
                "seen_by_cgwindowlist": True,
                "seen_by_osascript": False,
            })

    return results
