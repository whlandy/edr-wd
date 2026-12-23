"""
windows_pywinauto.py — Windows automation backend.

Exposes WindowsGUI through the AutomationBackend protocol. Win32 supplies
window identity, geometry, and lifecycle. The adapter uses pywinauto's UIA
implementation for control operations and semantic window root IDs.
"""

from __future__ import annotations

import re
import time
from typing import Optional, Any

import pyautogui

from .base import lock_criteria_mismatch, release_window_lock_if_window_changed
from .native_inventory import _uia_from_native, native_window_snapshot

# Win32 生命周期事件常量(实例跟踪订阅范围;§7.4)。
from .instance_events import (  # noqa: E402,F401 — re-export for tests
    EVENT_OBJECT_CREATE,
    EVENT_OBJECT_DESTROY,
    EVENT_OBJECT_HIDE,
    EVENT_OBJECT_SHOW,
    LIFECYCLE_EVENT_IDS,
)

# pywinauto_client is Windows-only and depends on pywinauto + psutil, which
# are NOT installed on macOS targets. We import it lazily inside __init__
# so that `from automation import create_backend; create_backend("macos_…")`
# never touches pywinauto on a Mac.



class WindowsPywinautoBackend:
    """AutomationBackend implementation for Windows (UIA via pywinauto)."""

    def __init__(self) -> None:
        # Lazy import: Windows-only dependency. macOS targets never
        # instantiate this backend.
        try:
            from ..pywinauto_client import WindowsGUI
        except ImportError:
            from pywinauto_client import WindowsGUI
        self._gui = WindowsGUI()
        self._window_lock: dict | None = None
        self._gui.pointer_guard = lambda x, y: self._guarded_pointer(
            "semantic_pointer", ((int(x), int(y)),)
        )

    # ── Identity ──────────────────────────────────────────────────────────────

    @property
    def backend(self) -> str:
        return self._gui.backend  # 'uia' or 'win32' depending on construction

    @property
    def connected_app(self):
        """Expose the connected pywinauto Application (used by status tool)."""
        return self._gui.app

    @property
    def connected_app_instance(self):
        """Expose the connected app object for restore_edr and similar helpers."""
        return self._gui.app

    @property
    def main_window(self):
        """Expose the connected main window (used by status tool)."""
        return self._gui.main_window

    # ── Window lock ──────────────────────────────────────────────────────────

    @staticmethod
    def _win32_foreground_state() -> dict:
        """Live: resolve the *Win32* foreground (top-most) window via ctypes.

        P0.2 (docs/todo/window-scoped-scroll-and-verification.md) prefers the
        Win32 foreground HWND/PID/title/rect over a pywinauto-only active
        window because `pywinauto.Desktop().get_active()` is unreliable under
        RDP / when the interactive desktop is locked or switched.

        Uses only stdlib ctypes (no pywinauto, no psutil required to resolve
        identity — pid-to-process-name is best-effort). Returns
        `{"ok": False, ...}` when the Win32 API is unavailable (non-Windows
        host) or the call fails, so callers degrade to the pywinauto fallback.
        """
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return {"ok": False, "error": "GetForegroundWindow returned NULL"}
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            pid = int(pid.value)
            # title
            length = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value or ""
            # rect
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            r = {
                "left": int(rect.left), "top": int(rect.top),
                "right": int(rect.right), "bottom": int(rect.bottom),
                "width": int(rect.right - rect.left),
                "height": int(rect.bottom - rect.top),
            }
            process_name = None
            if pid:
                try:
                    import psutil
                    process_name = psutil.Process(pid).name()
                except Exception:
                    pass
            return {
                "ok": True,
                "handle": int(hwnd),
                "title": title,
                "pid": pid,
                "process_name": process_name,
                "rectangle": r,
                "source": "win32_foreground",
            }
        except Exception as e:  # pragma: no cover - live-only / non-Windows
            return {"ok": False, "error": str(e), "source": "win32_foreground"}

    def _active_window_state(self) -> dict:
        try:
            # P0.2: prefer the Win32 foreground HWND/PID/title/rect when it is
            # available — it is the authoritative notion of "frontmost" under
            # RDP. Fall back to pywinauto's Desktop.get_active().
            fg = self._win32_foreground_state()
            if fg.get("ok"):
                return fg
            from pywinauto import Desktop
            active = Desktop(backend=self.backend).get_active()
            title = active.window_text()
            pid = active.process_id()
            process_name = None
            try:
                import psutil
                process_name = psutil.Process(pid).name()
            except Exception:
                pass
            rect = None
            handle = None
            try:
                handle = int(active.handle)
            except Exception:
                pass
            try:
                r = active.rectangle()
                rect = {"x": r.left, "y": r.top, "w": r.width(), "h": r.height()}
            except Exception:
                pass
            return {
                "ok": True,
                "handle": handle,
                "title": title,
                "pid": pid,
                "process_name": process_name,
                "rectangle": rect,
                "source": "pywinauto_active",
            }
        except Exception as e:
            return {"ok": False, "error": str(e)}


    def _connected_window_state(self) -> dict:
        win = self._gui.main_window
        if win is None:
            return {"ok": False, "error": "Not connected"}
        try:
            title = win.window_text()
        except Exception:
            title = ""
        try:
            pid = win.process_id()
        except Exception:
            pid = None
        process_name = None
        if pid:
            try:
                import psutil
                process_name = psutil.Process(pid).name()
            except Exception:
                pass
        rect = None
        handle = None
        try:
            handle = int(win.handle)
        except Exception:
            pass
        try:
            r = win.rectangle()
            rect = {"x": r.left, "y": r.top, "w": r.width(), "h": r.height()}
        except Exception:
            pass
        return {
            "ok": True,
            "handle": handle,
            "title": title,
            "pid": pid,
            "process_name": process_name,
            "rectangle": rect,
        }

    @staticmethod
    def _state_rectangle(state: dict) -> Optional[dict]:
        """Normalize a state rect to {x,y,w,h}; None when unavailable."""
        rect = (state or {}).get("rectangle")
        if not isinstance(rect, dict):
            return None
        if {"x", "y", "w", "h"} <= rect.keys():
            out = {"x": rect["x"], "y": rect["y"], "w": rect["w"], "h": rect["h"]}
        elif {"left", "top", "width", "height"} <= rect.keys():
            out = {
                "x": rect["left"], "y": rect["top"],
                "w": rect["width"], "h": rect["height"],
            }
        else:
            return None
        try:
            if int(out["w"]) <= 0 or int(out["h"]) <= 0:
                return None
        except (TypeError, ValueError):
            return None
        return out

    def _refresh_lock_geometry(self, lock: dict, state: dict) -> Optional[dict]:
        """Keep the lock's snapshot geometry on the live window.

        The lock is an identity claim (pid/process/title) plus the geometry
        that window-relative coordinate math depends on. Activation and later
        moves change the rect, so a snapshot taken earlier stops describing
        the window the lock still legitimately owns. Refreshing here makes a
        lock labelled `ok` describe the live window instead of going stale
        while still reported as locked (D103).
        """
        live = self._state_rectangle(state)
        if live is None:
            return None
        previous = self._state_rectangle(lock.get("snapshot") or {})
        if previous == live:
            return None
        lock["snapshot"] = state
        history = lock.get("geometry_history")
        if not isinstance(history, list):
            history = lock["geometry_history"] = []
        history.append({"previous": previous, "current": live})
        del history[:-8]
        return {"previous": previous, "current": live}

    def _state_matches_lock(self, state: dict, lock: dict) -> bool:
        if not state.get("ok"):
            return False
        if lock.get("pid") is not None and state.get("pid") != lock.get("pid"):
            return False
        if lock.get("process_name"):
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
        return True

    def _activate_locked_window(self) -> dict:
        if self._gui.main_window is None:
            return {"ok": False, "error": "No connected main window to activate"}
        try:
            self._gui.main_window.restore()
        except Exception:
            pass
        try:
            self._gui.main_window.set_focus()
            time.sleep(0.2)
            return {"ok": True, "method": "pywinauto.set_focus"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def lock_window(
        self,
        title_re: Optional[str] = None,
        process_name: Optional[str] = None,
        pid: Optional[int] = None,
        strict: bool = True,
        activate: bool = True,
    ) -> dict:
        # A minimized window reports its app name instead of its title through
        # UIA (e.g. "EDRClient" rather than "Huawei HiSec Endpoint"), which
        # fails the criteria check. Restore it first via the existing
        # activate helper, then read the live state.
        try:
            if self._gui.is_minimized():
                self._activate_locked_window()
        except Exception:
            pass
        state = self._connected_window_state()
        if not state.get("ok"):
            state = self._active_window_state()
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
                    "handle": state.get("handle"),
                },
            }
        # Identity always describes the window actually locked; caller
        # arguments only fill gaps the live observation could not supply.
        lock = {
            "backend": "windows_pywinauto",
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
            return {"ok": False, "code": verify.get("code"),
                    "error": verify.get("error"), "lock": lock, "verify": verify}
        return {"ok": True, "lock": lock, "verify": verify}

    def unlock_window(self) -> dict:
        previous = self._window_lock
        self._window_lock = None
        return {"ok": True, "previous": previous}

    def get_window_lock(self) -> dict:
        return {"ok": True, "locked": self._window_lock is not None, "lock": self._window_lock}

    def _locked_window_still_exists(self) -> dict:
        """Check the locked window still exists (title/process/pid), without
        requiring it to be frontmost. Used by the `strict=False` degraded path.

        Best-effort: falls back to `is_window_open` when available; returns
        `{"ok": False, "reason": ...}` if the existence check is inconclusive
        (e.g. no connected backend in tests)."""
        lock = self._window_lock
        if not isinstance(lock, dict):
            return {"ok": False, "reason": "no lock"}
        title_re = lock.get("title_re")
        process_name = lock.get("process_name") or lock.get("snapshot", {}).get("process_name")
        pid = lock.get("pid")
        try:
            import re as _re
            probe = _re.compile(str(title_re or ""))
        except Exception:
            probe = None
        try:
            enumerator = getattr(self, "_enumerate_top_windows_windows", None)
            if callable(enumerator):
                windows = enumerator()
            else:
                windows = []
            for w in windows:
                title = w.get("title") or ""
                if probe is not None and not probe.search(title):
                    continue
                if process_name:
                    cur = str(w.get("process_name") or "").lower().removesuffix(".exe")
                    exp = str(process_name).lower().removesuffix(".exe")
                    if exp not in cur and cur not in exp:
                        continue
                if pid is not None and w.get("pid") != int(pid):
                    continue
                return {"ok": True, "window": w}
            return {"ok": False, "reason": "locked window no longer found"}
        except Exception as e:  # pragma: no cover - live-only
            return {"ok": False, "reason": f"existence check failed: {e}"}

    def _safe_connected_state(self) -> dict:
        """Connected-window observation, or {} when unavailable.

        Used only to refresh lock geometry during verification; a backend
        without a connected window (or an offline stub) simply yields nothing.
        """
        try:
            state = self._connected_window_state()
        except Exception:
            return {}
        return state if isinstance(state, dict) and state.get("ok") else {}

    def verify_window_lock(self, activate: bool = True) -> dict:
        """Harden window-lock verification under RDP (P0.2).

        Prefers the Win32 foreground HWND/PID/title/rect (ctypes) over a
        pywinauto-only active window. The lock's `strict` flag governs how
        much we require of the *foreground*:

          * `strict=True`  — the foreground must be verified to own the lock
            (matching pid/handle/process/title). If foreground ownership
            cannot be verified or does not match, we block (`ok=False`).
          * `strict=False` — even when the foreground is not verifiable, we
            still check the locked window *exists* (and, when a connected
            window is present, its process ownership) and only then allow
            dispatch, explicitly marking the result `degraded=True`.

        Degraded verification is surfaced in the result payload via
        `degraded`, `degraded_reason`, and a `verification` detail block.
        """
        if self._window_lock is None:
            return {"ok": True, "locked": False}
        lock = self._window_lock
        strict = bool(lock.get("strict", True))
        state = self._active_window_state()
        matched = self._state_matches_lock(state, lock)

        def _full(extra=None):
            # A verified lock describes the live window: activation (restore)
            # or a move between snapshot and verify must not leave an ok lock
            # carrying pre-activation geometry (D103).
            geometry = self._refresh_lock_geometry(
                lock, self._safe_connected_state() or state
            )
            out = {
                "ok": True,
                "locked": True,
                "active": state,
                "foreground": {"source": state.get("source"), "handle": state.get("handle")},
                "foreground_verified": True,
                "degraded": False,
                "degraded_reason": None,
                "verification": {
                    "source": state.get("source"),
                    "strict": strict,
                    "method": "foreground_ownership",
                },
                "lock": lock,
            }
            if geometry is not None:
                out["geometry_refreshed"] = geometry
            if extra is not None:
                out.update(extra)
            return out

        if matched:
            return _full()

        # Foreground ownership not (yet) verified. Try one (re)activation to
        # bring the locked window forward, then re-check.
        activation = None
        if activate:
            activation = self._activate_locked_window()
            state = self._active_window_state()
            matched = self._state_matches_lock(state, lock)

        if matched:
            return _full({"activation": activation})

        if strict and not state.get("ok"):
            # There is no input desktop to ask (the session is disconnected or
            # not rendering), which is a different fact from "another window
            # owns the foreground".  Verify what remains verifiable — the
            # locked window still exists and still belongs to the expected
            # process — and mark the result as never having seen a foreground.
            # Coordinate dispatch refuses this state separately; observation,
            # capture and semantic actions do not need a frontmost window.
            existence = self._headless_lock_ownership(lock)
            if existence.get("ok") is True:
                geometry = self._refresh_lock_geometry(
                    lock, self._safe_connected_state()
                )
                out = {
                    "ok": True,
                    "locked": True,
                    "active": state,
                    "foreground": {"source": state.get("source"), "handle": None},
                    "foreground_verified": False,
                    "degraded": True,
                    "degraded_reason": (
                        "no input desktop; verified window existence + process ownership"
                    ),
                    "verification": {
                        "source": state.get("source"),
                        "strict": True,
                        "method": "headless_existence",
                        "existence": existence,
                    },
                    "lock": lock,
                    "activation": activation,
                }
                if geometry is not None:
                    out["geometry_refreshed"] = geometry
                return out

        if strict:
            # RDP/foreground could not be verified — block, never dispatch.
            return {
                "ok": False,
                "locked": True,
                "foreground_verified": False,
                "error": "Window lock mismatch (strict): foreground ownership could not be verified",
                "code": "verification_unavailable" if not state.get("ok") else "ownership_mismatch",
                "active": state,
                "foreground": {"source": state.get("source"), "handle": state.get("handle")},
                "degraded": True,
                "degraded_reason": "strict verification failed",
                "verification": {
                    "source": state.get("source"),
                    "strict": True,
                    "method": "foreground_ownership",
                    "matched": matched,
                },
                "lock": lock,
                "activation": activation,
            }

        # strict=False: still check the window exists + process ownership
        # before allowing a degraded dispatch.
        existence = self._locked_window_still_exists()
        existence_ok = existence.get("ok") is True
        connected = self._connected_window_state()
        process_ok = True
        if lock.get("process_name"):
            expected = str(lock["process_name"]).lower().removesuffix(".exe")
            actual = str(connected.get("process_name") or "").lower().removesuffix(".exe") if connected.get("ok") else ""
            if actual and expected and expected != actual:
                process_ok = False
        if not existence_ok or not process_ok:
            _reason = (existence.get("reason") or "window existence unconfirmed") if not existence_ok else "connected process ownership mismatch"
            return {
                "ok": False,
                "locked": True,
                "error": "Window lock mismatch (degraded): " + str(_reason),
                "code": "verification_unavailable",
                "active": state,
                "foreground": {"source": state.get("source"), "handle": state.get("handle")},
                "foreground_verified": False,
                "degraded": True,
                "degraded_reason": "strict=False but window existence/ownership could not be confirmed",
                "verification": {
                    "source": state.get("source"),
                    "strict": False,
                    "method": "degraded_existence",
                    "existence": existence,
                    "process_ok": process_ok,
                },
                "lock": lock,
                "activation": activation,
            }
        geometry = self._refresh_lock_geometry(
            lock, self._safe_connected_state() or connected
        )
        out = {
            "ok": True,
            "locked": True,
            "active": state,
            "foreground": {"source": state.get("source"), "handle": state.get("handle")},
            "foreground_verified": False,
            "degraded": True,
            "degraded_reason": "foreground not verifiable; verified window existence + process ownership",
            "verification": {
                "source": state.get("source"),
                "strict": False,
                "method": "degraded_existence",
                "existence": existence,
                "process_ok": process_ok,
            },
            "lock": lock,
            "activation": activation,
        }
        if geometry is not None:
            out["geometry_refreshed"] = geometry
        return out

    @staticmethod
    def _win32_window_owner(handle) -> dict:
        """Existence and owning process of a HWND, without UIA or a desktop.

        The UIA enumerator and the connected-window state both stop answering
        when the session is not rendering, which is precisely when this check
        has to work.  ctypes + psutil need neither.
        """
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            hwnd = int(handle)
            if not user32.IsWindow(hwnd):
                return {"ok": False, "reason": "locked window handle no longer exists"}
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            owner = int(pid.value)
            if owner <= 0:
                return {"ok": False, "reason": "locked window has no owning process"}
            name = None
            try:
                import psutil

                name = psutil.Process(owner).name()
            except Exception:
                pass
            return {
                "ok": True, "handle": hwnd, "pid": owner,
                "process_name": name, "source": "win32_owner",
            }
        except Exception as exc:
            return {"ok": False, "reason": f"win32 ownership probe failed: {exc}"}

    def _headless_lock_ownership(self, lock: dict) -> dict:
        """Confirm the locked window still exists and still belongs to us.

        This is the only evidence available with no input desktop, so it must
        be positive: anything unconfirmed fails closed rather than granting the
        degraded pass.
        """
        handle = lock.get("handle")
        if not handle:
            return {"ok": False, "reason": "lock has no window handle to verify"}
        owner = self._win32_window_owner(handle)
        if not owner.get("ok"):
            return owner
        expected_pid = lock.get("pid")
        if expected_pid is not None and int(expected_pid) != owner["pid"]:
            return {
                "ok": False,
                "reason": "locked handle is now owned by a different process id",
                "owner": owner,
            }
        expected_name = lock.get("process_name")
        if expected_name:
            actual = str(owner.get("process_name") or "").lower().removesuffix(".exe")
            if not actual:
                return {
                    "ok": False,
                    "reason": "owning process name could not be resolved",
                    "owner": owner,
                }
            if actual != str(expected_name).lower().removesuffix(".exe"):
                return {
                    "ok": False,
                    "reason": "locked handle is now owned by a different process",
                    "owner": owner,
                }
        return {"ok": True, "owner": owner, "method": "win32_owner"}

    def _ensure_window_lock(self, *, require_foreground: bool = True) -> Optional[dict]:
        check = self.verify_window_lock(activate=True)
        if not check.get("ok"):
            return check
        if require_foreground and check.get("foreground_verified") is False:
            # Injecting screen coordinates needs a real frontmost window: with
            # no input desktop the click would land nowhere, or on whatever
            # appears later.  Existence alone is not enough to authorise it.
            return {
                "ok": False,
                "locked": True,
                "code": "input_desktop_unavailable",
                "error": (
                    "coordinate input requires a verified foreground window; "
                    "the session has no input desktop"
                ),
                "verification": check.get("verification"),
                "lock": check.get("lock"),
            }
        return None

    def _ensure_click_process(self, expected_process_name: Optional[str]) -> Optional[dict]:
        state = self._connected_window_state()
        connected = state.get("process_name") if state.get("ok") else None
        normalize = lambda value: str(value or "").lower().removesuffix(".exe")
        connected_normalized = normalize(connected)
        if not expected_process_name:
            if connected_normalized in {"hisecendpointagent", "edrclient"}:
                return {
                    "ok": False,
                    "code": "click_context_required",
                    "error": (
                        "HiSec clicks require expected_process_name to distinguish "
                        "HisecEndpointAgent.exe from EDRClient.exe"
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

    def list_windows(self) -> dict:
        return self._gui.list_windows()

    def process_name_for_pid(self, pid: int) -> Optional[str]:
        return self._gui.process_name_for_pid(pid)

    def is_window_open(
        self,
        title_re: Optional[str] = None,
        process_name: Optional[str] = None,
        class_name: Optional[str] = None,
    ) -> dict:
        return self._gui.is_window_open(title_re, process_name, class_name)  # type: ignore[arg-type]

    # ---- 本 run 强实例跟踪(§7.4/§8;生产实装) ----

    def lifecycle_event_stream(self):
        """本 run 原生生命周期事件源:SetWinEventHook 订阅
        create/destroy/hide/show,回调/消息循环线程经
        target.automation.instance_events 实现;订阅失败/线程故障
        如实暴露(协商据此 unsupported)。订阅建立即枚举既有窗口
        作为基线(0148:不要求用户先重开窗口)。"""
        from .instance_events import WindowsEventHookSource
        return WindowsEventHookSource(
            existing_windows_provider=self._enumerate_top_windows_windows)

    def window_sequence_capability(self) -> dict:
        """生产协商协议(0346 复验修订):**显式 decided_by=
        instance-tracker** 标记 — 本 backend 无独立于事件源的强实例
        能力声明,能力由 server 侧 RunInstanceTracker 按本 run 真实
        事件源/代际/覆盖事实判定。非协议自报(如仅 supported=false)
        将按权威自报处理 → 显式拒绝(否决权保留)。"""
        return {"decided_by": "instance-tracker",
                "note": ("capability decided by this run's "
                         "instance tracker; backend does not self-report "
                         "strong")}

    def wait_window(
        self,
        title_re: Optional[str] = None,
        process_name: Optional[str] = None,
        class_name: Optional[str] = None,
        timeout: float = 10.0,
        interval: float = 0.5,
    ) -> dict:
        return self._gui.wait_window(
            title_re, process_name, class_name, timeout, interval,  # type: ignore[arg-type]
        )

    def focus_existing_window(self, *, handle: int, pid: int, title: str,
                              process_name: str) -> dict:
        """Focus the selected live HWND; never resolve or launch an application."""
        try:
            from pywinauto import Desktop
            window = Desktop(backend="uia").window(handle=int(handle)).wrapper_object()
            def same_identity():
                return (window.process_id() == int(pid)
                        and window.window_text() == title
                        and (self.process_name_for_pid(pid) or "").casefold()
                        == process_name.casefold())
            if not same_identity():
                return {"ok": False, "code": "recording_window_stale",
                        "error": "所选窗口身份已变化，请刷新后重新选择"}
            window.set_focus()
            if not same_identity():
                return {"ok": False, "code": "recording_window_stale",
                        "error": "聚焦期间窗口身份已变化，请重新选择"}
            return {"ok": True, "method": "focus_existing_window", "handle": handle,
                    "pid": pid}
        except Exception as exc:
            return {"ok": False, "code": "recording_window_focus_failed",
                    "error": str(exc)}

    def activate_app(
        self,
        app_name: Optional[str] = None,
        bundle_id: Optional[str] = None,
    ) -> dict:
        """Activate an App Paths-registered Windows application only."""
        if bundle_id or not app_name:
            return {"ok": False, "code": "registered_app_invalid",
                    "error": "Windows activate_app requires a registered app_name"}
        return self.activate_registered_app(app_name)

    def activate_registered_app(self, application_id: str,
                                *, _resolve=None, _launch=None) -> dict:
        import os
        import re
        import subprocess
        if not isinstance(application_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.exe", application_id):
            return {"ok": False, "code": "registered_app_invalid",
                    "error": "application_id must be an executable basename"}

        def resolve(name):
            try:
                import winreg
                for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                    try:
                        with winreg.OpenKey(hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}") as key:
                            value, _ = winreg.QueryValueEx(key, None)
                            if isinstance(value, str) and os.path.isfile(value):
                                return value
                    except OSError:
                        continue
            except ImportError:
                pass
            return None

        path = (_resolve or resolve)(application_id)
        if not isinstance(path, str) or not os.path.isabs(path) or not path.lower().endswith(application_id.lower()):
            return {"ok": False, "code": "registered_app_not_found",
                    "error": "application is not installed in App Paths"}
        running = [window for window in self._enumerate_top_windows_windows()
                   if str(window.get("process_name") or "").lower() == application_id.lower()]
        if len(running) == 1:
            try:
                from pywinauto import Desktop
                Desktop(backend="uia").window(handle=running[0]["handle"]).set_focus()
            except Exception as exc:
                return {"ok": False, "code": "registered_app_focus_failed", "error": str(exc)}
            return {"ok": True, "method": "focus_registered", "application_id": application_id}
        if len(running) > 1:
            return {"ok": False, "code": "window_role_ambiguous",
                    "error": "registered application has multiple windows"}
        try:
            (_launch or (lambda value: subprocess.Popen([value])))(path)
        except OSError as exc:
            return {"ok": False, "code": "registered_app_launch_failed", "error": str(exc)}
        return {"ok": True, "method": "launch_registered", "application_id": application_id}

    def screenshot(self, path: Optional[str] = None) -> dict:
        return self._gui.screenshot(path)  # type: ignore[arg-type]

    def _guarded_pointer(self, action: str, points: tuple[tuple[int, int], ...],
                         *, coordinate_space: str = "screen") -> tuple[tuple[int, int], ...] | dict:
        """Authorize at the backend injection boundary, including legacy MCP calls."""
        try:
            from ..windowing.models import WindowIdentity
            from ..windowing.guard import WindowGuard
            from .window_scope import WindowScopeError
        except ImportError:  # target-local deployment
            from windowing.models import WindowIdentity
            from windowing.guard import WindowGuard
            from automation.window_scope import WindowScopeError
        lock = (self.get_window_lock().get("lock") or {})
        snapshot = dict(lock.get("snapshot") or {})
        snapshot.setdefault("handle", lock.get("handle"))
        snapshot.setdefault("pid", lock.get("pid"))
        snapshot.setdefault("process_name", lock.get("process_name"))
        try:
            identity = WindowIdentity.from_native(
                snapshot, session_id="legacy", backend="windows_pywinauto",
                generation=int(lock.get("generation") or 1),
            )
            guard = WindowGuard(
                verify_lock=self.verify_window_lock, get_lock=self.get_window_lock,
                enumerate_windows=self._enumerate_top_windows_windows,
                hit_test=self._hit_test_top_window_windows,
            )
            if action == "drag":
                return guard.authorize_drag_path(identity, points[0], points[-1],
                                                 coordinate_space=coordinate_space)
            return guard.authorize_pointer(identity, points, coordinate_space, action)
        except (ValueError, WindowScopeError) as exc:
            return {"ok": False, "code": getattr(exc, "code", "pointer_target_mismatch"),
                    "error": str(exc)}

    def click_at(self, x: int, y: int, expected_process_name: Optional[str] = None) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        if isinstance(guarded := self._guarded_pointer("click", ((x, y),)), dict):
            return guarded
        result = self._gui.click_at(x, y)
        result.setdefault("process_name", self._connected_window_state().get("process_name"))
        return result

    def double_click_at(self, x: int, y: int, expected_process_name: Optional[str] = None) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        if isinstance(guarded := self._guarded_pointer("double_click", ((x, y),)), dict):
            return guarded
        try:
            pyautogui.doubleClick(x=int(x), y=int(y), button="left")
            return {"ok": True, "method": "pyautogui.doubleClick", "x": int(x), "y": int(y)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def right_click_at(self, x: int, y: int, expected_process_name: Optional[str] = None) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        if isinstance(guarded := self._guarded_pointer("right_click", ((x, y),)), dict):
            return guarded
        try:
            pyautogui.rightClick(x=int(x), y=int(y))
            return {"ok": True, "method": "pyautogui.rightClick", "x": int(x), "y": int(y)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def middle_click_at(self, x: int, y: int, expected_process_name: Optional[str] = None) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        if isinstance(guarded := self._guarded_pointer("middle_click", ((x, y),)), dict):
            return guarded
        try:
            pyautogui.middleClick(x=int(x), y=int(y))
            return {"ok": True, "method": "pyautogui.middleClick", "x": int(x), "y": int(y)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def hover_at(self, x: int, y: int) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if isinstance(guarded := self._guarded_pointer("hover", ((x, y),)), dict):
            return guarded
        try:
            pyautogui.moveTo(int(x), int(y))
            return {"ok": True, "method": "pyautogui.moveTo", "x": int(x), "y": int(y)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def drag(self, x1: int, y1: int, x2: int, y2: int, duration: float = 0.25) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if isinstance(guarded := self._guarded_pointer("drag", ((x1, y1), (x2, y2))), dict):
            return guarded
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
        if x is None or y is None:
            return {"ok": False, "code": "pointer_target_mismatch",
                    "error": "scroll requires an explicit point in the locked window"}
        if isinstance(guarded := self._guarded_pointer("scroll", ((x, y),)), dict):
            return guarded
        try:
            if x is not None and y is not None:
                pyautogui.moveTo(int(x), int(y))
            pyautogui.scroll(int(clicks))
            payload = {"ok": True, "method": "pyautogui.scroll", "clicks": int(clicks)}
            if x is not None and y is not None:
                payload["point"] = {"x": int(x), "y": int(y)}
            # P0.1: the raw `scroll(clicks, x, y)` primitive is unscoped &
            # low-level — it acts on whatever top-level window owns the point.
            payload["scope"] = "screen_unscoped"
            return payload
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── P0.1 window-scoped scroll ─────────────────────────────────────────────
    #
    # Extends/wraps the raw `scroll` primitive with window binding. The caller
    # supplies coordinate_space="window" plus window + process + optional PID
    # selectors; we resolve a unique top-level window, convert window-relative
    # coordinates to screen coordinates, verify the point belongs to the target
    # window (and is not occluded by another top-level window), then dispatch
    # pyautogui.scroll. The resolution/ownership decisions live in
    # target/automation/window_scope.py (pure & unit-tested); this method only
    # gathers live window info + a Win32 point hit-test and drives them.
    #
    # `_enumerate_windows` and `_hit_test_top_window` are injectable so the
    # orchestration can be unit-tested with fakes on non-Windows hosts.

    @staticmethod
    def _enumerate_top_windows_windows(*, strict: bool = False) -> list:
        """Join native inventory to UIA only for each window's semantic root ID."""
        import psutil

        def process_name(pid):
            try:
                return psutil.Process(pid).name()
            except psutil.Error:
                return None

        try:
            windows = native_window_snapshot(process_name)
        except (OSError, AttributeError) as exc:
            if strict:
                raise ValueError("window_inventory_unavailable") from exc
            return []
        rows = []
        for window in windows:
            if strict and not window["process_name"]:
                raise ValueError("window_inventory_unavailable")
            root_control_id = ""
            try:
                projection = _uia_from_native(window["handle"])
                if (int(projection.handle) == window["handle"]
                        and projection.process_id() == window["process_id"]):
                    root_control_id = str(projection.element_info.automation_id or "")
            except Exception:
                # UIA may be unavailable or the window may close during enrichment.
                pass
            rect = window["rectangle"]
            rows.append({
                "handle": window["handle"], "title": window["title"],
                "process_name": window["process_name"] or "", "pid": window["process_id"],
                "class_name": window["class_name"], "root_control_id": root_control_id,
                "parent_native_id": window["owner_handle"], "foreground": window["foreground"],
                "rect": {"left": rect["x"], "top": rect["y"],
                         "right": rect["x"] + rect["w"], "bottom": rect["y"] + rect["h"],
                         "width": rect["w"], "height": rect["h"]},
            })
        return rows

    @staticmethod
    def _hit_test_top_window_windows(screen_x: int, screen_y: int) -> Optional[int]:
        """Live: Win32 WindowFromPoint -> top-level ancestor hwnd.

        Returns None when the Win32 call is unavailable (non-Windows host).
        """
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            pt = wintypes.POINT(int(screen_x), int(screen_y))
            hwnd = user32.WindowFromPoint(pt)
            if not hwnd:
                return None
            return int(user32.GetAncestor(hwnd, 2))  # GA_ROOT = 2
        except Exception:  # pragma: no cover - live-only (Win32 absent on macOS)
            return None

    def scroll_window(
        self,
        clicks: int,
        x: int,
        y: int,
        window_title_re: Optional[str] = None,
        expected_process_name: Optional[str] = None,
        expected_pid: Optional[int] = None,
        *,
        _enumerate_windows=None,
        _hit_test_top_window=None,
    ) -> dict:
        """Window-scoped scroll (P0.1).

        Coordinates (x, y) are window-relative. The event is dispatched only if
        a unique target window resolves from the selectors and the converted
        screen point belongs to that window and is not covered by another
        top-level window.

        Returned envelope includes `scope` and a thin `window` identity so the
        caller can distinguish scoped from unscoped scrolls.
        """
        try:
            from ..automation.window_scope import (
                WindowScopeError,
                assert_owned_and_unoccluded,
                resolve_unique_window,
                to_screen,
            )
        except ImportError:
            from automation.window_scope import (
                WindowScopeError,
                assert_owned_and_unoccluded,
                resolve_unique_window,
                to_screen,
            )

        enumerate_windows = _enumerate_windows or self._enumerate_top_windows_windows
        hit_test = _hit_test_top_window or self._hit_test_top_window_windows

        try:
            windows = enumerate_windows()
        except Exception as e:
            return {"ok": False, "code": "window_enum_failed", "error": str(e)}

        target, err = resolve_unique_window(
            windows,
            title_re=window_title_re,
            process_name=expected_process_name,
            pid=expected_pid,
        )
        if target is None:
            assert err is not None, "resolve_unique_window failed without an error"
            return {
                "ok": False,
                "code": err.code,
                "error": str(err),
                "scope": "window",
            }

        try:
            sx, sy = to_screen(target["rect"], x, y)
        except Exception as e:
            return {"ok": False, "code": "coord_conversion_failed", "error": str(e)}

        hit_handle = None
        try:
            hit_handle = hit_test(sx, sy)
        except Exception:
            hit_handle = None

        try:
            assert_owned_and_unoccluded(
                target, windows, sx, sy, hit_test_handle=hit_handle
            )
        except WindowScopeError as e:
            return {
                "ok": False,
                "code": e.code,
                "error": str(e),
                "scope": "window",
                "point": {"x": sx, "y": sy},
            }

        # Public MCP callers cannot inject these test-only probes. In the live
        # route, use the same native lock/foreground/generation guard as every
        # other pointer action immediately before the wheel event.
        if _enumerate_windows is None and _hit_test_top_window is None:
            guarded = self._guarded_pointer("scroll_window", ((int(x), int(y)),),
                                            coordinate_space="window")
            if isinstance(guarded, dict):
                return {**guarded, "scope": "window"}

        try:
            pyautogui.moveTo(int(sx), int(sy))
            pyautogui.scroll(int(clicks))
        except Exception as e:
            return {"ok": False, "error": str(e), "scope": "window"}

        return {
            "ok": True,
            "method": "pyautogui.scroll",
            "clicks": int(clicks),
            "scope": "window",
            "point": {"x": sx, "y": sy},
            "window": {
                "handle": target.get("handle"),
                "title": target.get("title"),
                "process_name": target.get("process_name"),
                "pid": target.get("pid"),
                "rect": target.get("rect"),
            },
        }


    # ── Connect-required ──────────────────────────────────────────────────────

    def connect_window_identity(self, handle: int, pid: int, timeout: float = 10.0) -> dict:
        """Connect the exact window already resolved by the session registry."""
        return self._gui.connect_by_window(int(handle), int(pid), timeout)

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
        process = process_name or app_name
        given = [
            name for name, value in (
                ("title_re", title_re), ("process_name", process), ("pid", pid),
            ) if value not in (None, "")
        ]
        if not given:
            return {"ok": False, "error": "Must specify title_re, process_name, pid, or app_name"}
        # connect rebinds the session to a new window; a lock left by a
        # previous session (crash recovery, caller abandoned after lock_window)
        # belongs to the old identity and must not survive the rebind.  With no
        # lock present, pointer injection is fail-closed at the WindowGuard
        # boundary, so clearing here never widens authorization.  A failed
        # connect attempt restores the lock — only a real rebind drops it.
        released = getattr(self, "_window_lock", None)
        if released is not None:
            self._window_lock = None
        if len(given) > 1:
            # Every supplied criterion must hold.  Dispatching on the first one
            # and ignoring the rest silently connects to a same-titled window
            # of a different process, which later shows up as a window lock
            # whose recorded identity contradicts its handle.
            result = self._connect_matching_all(title_re, process, pid, timeout)
        elif title_re:
            result = self._gui.connect_by_title(title_re, timeout)
        elif process:
            result = self._gui.connect_by_process(process, timeout)
        else:
            result = self._connect_matching_all(None, None, pid, timeout)
            if result.get("code") == "connect_target_ambiguous":
                result["code"] = "window_identity_ambiguous"
        if released is None:
            return result
        if result.get("ok") is True:
            result["released_window_lock"] = {
                key: released.get(key) for key in ("handle", "pid", "title_re", "process_name")
            }
        else:
            self._window_lock = released
        return result

    def _connect_matching_all(
        self,
        title_re: Optional[str],
        process_name: Optional[str],
        pid: Optional[int],
        timeout: float,
    ) -> dict:
        """Connect to the one window satisfying every supplied criterion."""
        if title_re is None and process_name is None:
            # PID-only path: the real client's is_window_open always passes
            # require_filter=True (pywinauto_client.is_window_open), so an
            # unfiltered query is refused with `window_filter_required`
            # (native_inventory.inspect_native_windows) — a PID-only connect
            # could never succeed against the real backend. Enumerate with
            # list_windows (no filter required) and apply the PID filter here.
            found = self._gui.list_windows()
        else:
            found = self._gui.is_window_open(title_re, process_name, None)
        if not found.get("ok"):
            return found
        candidates = [
            window for window in found.get("windows", [])
            if pid is None or window.get("process_id") == pid
        ]
        criteria = {"title_re": title_re, "process_name": process_name, "pid": pid}
        if not candidates:
            return {
                "ok": False,
                "code": "connect_target_not_found",
                "error": "no window satisfies every connect criterion",
                "criteria": criteria,
            }
        if len(candidates) > 1:
            return {
                "ok": False,
                "code": "connect_target_ambiguous",
                "error": "several windows satisfy every connect criterion",
                "criteria": criteria,
                "candidates": [
                    {
                        "title": window.get("title"),
                        "pid": window.get("process_id"),
                        "handle": window.get("handle"),
                    }
                    for window in candidates
                ],
            }
        window = candidates[0]
        target_pid, handle = window.get("process_id"), window.get("handle")
        if target_pid is None:
            return {
                "ok": False,
                "code": "connect_target_not_found",
                "error": "the matching window has no owning process id",
                "criteria": criteria,
            }
        connect_by_window = getattr(self._gui, "connect_by_window", None)
        if callable(connect_by_window) and handle is not None:
            return connect_by_window(handle, target_pid, timeout)
        return self._gui.connect_by_pid(target_pid)

    def dump_tree(self, window_title_re: Optional[str] = None, max_depth: int = 10) -> dict:
        return self._gui.dump_tree(window_title_re, max_depth=max_depth)  # type: ignore[arg-type]

    def dump_tree_for_window(self, handle: int, max_depth: int = 12) -> dict:
        return self._gui.dump_tree_for_window(handle, max_depth=max_depth)

    def find_control(
        self,
        text: Optional[str] = None,
        role: Optional[str] = None,
        identifier: Optional[str] = None,
        title_re: Optional[str] = None,
        max_depth: int = 10,
    ) -> dict:
        tree = self.dump_tree(max_depth=max_depth)
        if not tree.get("ok"):
            return tree
        controls = tree.get("controls", [])
        if not isinstance(controls, list):
            return {"ok": False, "error": "dump_tree returned no controls array"}
        title_rx = None
        if title_re:
            try:
                title_rx = re.compile(title_re)
            except re.error as e:
                return {"ok": False, "error": f"invalid title_re: {e}"}
        matches = []
        for control in controls:
            if not isinstance(control, dict):
                continue
            haystack = " ".join(
                str(control.get(k) or "")
                for k in ("text", "title", "name", "class_name", "automation_id")
            )
            if text and text not in haystack:
                continue
            if role and role.lower() not in str(control.get("control_type") or control.get("class_name") or "").lower():
                continue
            if identifier and identifier != str(control.get("automation_id") or ""):
                continue
            if title_rx and not title_rx.search(haystack):
                continue
            matches.append(control)
        return {
            "ok": bool(matches),
            "matches": matches,
            "count": len(matches),
            "error": None if matches else "No Windows control matched selector",
        }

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
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        # `timeout` is accepted for backend uniformity but WindowsGUI.click
        # does not yet take it — drop it from the positional args.
        # The WindowsGUI signatures predate PEP 604 (no Optional[]), so all
        # Optional -> non-Optional assignments are intentional. # type: ignore[call-overload]
        result = self._gui.click(  # type: ignore[call-overload]
            control_id, text, class_name, parent_text, automation_id,
            auto_id_contains, auto_id_suffix, parent_of, control_type,
            parent_fallback,
        )
        if isinstance(result, dict):
            state = self._connected_window_state()
            result.setdefault("process_name", state.get("process_name"))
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
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        # Same — drop timeout; click_target does not take it.
        result = self._gui.click_target(  # type: ignore[call-overload]
            control_id, text, class_name, parent_text, automation_id,
            auto_id_contains, auto_id_suffix, parent_of, control_type,
            x_offset, y_offset, parent_fallback,
        )
        if isinstance(result, dict):
            state = self._connected_window_state()
            result.setdefault("process_name", state.get("process_name"))
        return result

    def click_window_at(
        self,
        x: int,
        y: int,
        window_title_re: Optional[str] = None,
        expected_process_name: Optional[str] = None,
    ) -> dict:
        if (lock_error := self._ensure_window_lock()) is not None:
            return lock_error
        if (context_error := self._ensure_click_process(expected_process_name)) is not None:
            return context_error
        if isinstance(guarded := self._guarded_pointer("click_window", ((x, y),),
                                                       coordinate_space="window"), dict):
            return guarded
        result = self._gui.click_at(*guarded[0])
        result.setdefault("process_name", self._connected_window_state().get("process_name"))
        return result

    def type_text(
        self,
        text: Optional[str] = None,
        control_id: Optional[int] = None,
        class_name: Optional[str] = None,
        string: Optional[str] = None,
        automation_id: Optional[str] = None,
        control_type: Optional[str] = None,
    ) -> dict:
        """统一 backend 契约：`text` 是待写入的输入值（dispatch args.text）。

        MCP legacy 经 server 层以 kwargs 传入：`string`=输入值、`text`=定位文本。
        定位条件 = automation_id / control_type / control_id / class_name
        （外加 MCP legacy 路径的定位 text）。待写入值绝不兼作控件名称筛选：
        仅当不存在任何其它定位条件时（旧 golden 无 automation 身份）才按
        既有行为以 `text` 兜底定位。
        """
        if string is not None:
            input_value, locator_text = string, text
        else:
            input_value = text
            has_locator = any(
                value not in (None, "")
                for value in (automation_id, control_type, control_id, class_name)
            )
            locator_text = None if has_locator else text
        return self._gui.type_text(  # type: ignore[arg-type]
            control_id, locator_text, class_name, input_value,
            automation_id=automation_id, control_type=control_type,
        )

    def select(
        self,
        item: Optional[str] = None,
        index: Optional[int] = None,
        control_id: Optional[int] = None,
        text: Optional[str] = None,
        class_name: Optional[str] = None,
    ) -> dict:
        return self._gui.select(control_id, text, class_name, item, index)  # type: ignore[arg-type]

    def get_text(
        self,
        control_id: Optional[int] = None,
        text: Optional[str] = None,
        class_name: Optional[str] = None,
    ) -> dict:
        return self._gui.get_text(control_id, text, class_name)  # type: ignore[arg-type]

    # ── Region / container-row observation (region_query assertions) ────────
    # Real implementation, pending on-machine verification (offline semantics
    # are covered by unit tests with stub providers).

    def query_container_rows(
        self,
        container: Optional[dict] = None,
        fields: Optional[list] = None,
    ) -> dict:
        return self._gui.query_container_rows(container, fields)

    def read_component_values(
        self,
        components: Optional[list] = None,
    ) -> dict:
        return self._gui.read_component_values(components)

    # ── Windows HiSec EDR specific (not in AutomationBackend protocol) ─────

    def activate_edr(
        self,
        exe_path: Optional[str] = None,
        wait: bool = True,
        timeout: float = 15.0,
        edr_widget_auto_id: Optional[str] = None,
    ) -> dict:
        """
        Windows-specific. Ensure the HiSecEndpointAgent entry window and
        EDRClient target window are visible. Not part of the cross-platform
        protocol.
        """
        result = self._gui.activate_edr(  # type: ignore[call-overload]
            exe_path=exe_path, wait=wait, timeout=timeout,
            edr_widget_auto_id=edr_widget_auto_id,
        )
        # activate_edr rebinds the session's connected window inside the GUI
        # layer (agent fallback, client hand-off). A window lock left over
        # from before the rebind describes the old window and must not
        # survive into the new session's ownership context.
        released = release_window_lock_if_window_changed(self)
        if released is not None:
            result = dict(result)
            result["released_window_lock"] = released
        return result

    # Legacy aliases used by some external callers
    def connect_by_title(self, title_re: str, timeout: float = 10.0) -> dict:
        # These aliases rebind the connected window without connect()'s
        # stale-lock accounting (§7h); apply the same clear-on-success /
        # restore-on-failure shape here.
        released = getattr(self, "_window_lock", None)
        if released is not None:
            self._window_lock = None
        result = self._gui.connect_by_title(title_re, timeout)
        return self._alias_connect_result(result, released)

    def connect_by_process(self, process_name: str, timeout: float = 10.0) -> dict:
        released = getattr(self, "_window_lock", None)
        if released is not None:
            self._window_lock = None
        result = self._gui.connect_by_process(process_name, timeout)
        return self._alias_connect_result(result, released)

    def connect_by_pid(self, pid: int) -> dict:
        released = getattr(self, "_window_lock", None)
        if released is not None:
            self._window_lock = None
        result = self._gui.connect_by_pid(pid)
        return self._alias_connect_result(result, released)

    def _alias_connect_result(self, result: dict, released) -> dict:
        if released is None:
            return result
        if result.get("ok") is True:
            result = dict(result)
            result["released_window_lock"] = {
                key: released.get(key) for key in ("handle", "pid", "title_re", "process_name")
            }
        else:
            self._window_lock = released
        return result
