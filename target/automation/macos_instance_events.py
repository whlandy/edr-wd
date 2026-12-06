"""macOS 原生生命周期事件源(AXObserver;D89 修法的一半)。

与 Windows 的 ``SetWinEventHook`` 源对应:``AXObserver`` 对**单个应用
进程**订阅 ``AXWindowCreated`` / ``AXUIElementDestroyed``,回调在源自己
的 CFRunLoop 线程上交付。窗口的 ``native_id`` 取自私有符号
``_AXUIElementGetWindow``(AXUIElement → CGWindowID),也就是 macOS
backend 的 ``handle`` 本身 —— 实测 3489/3515 与 CGWindowList 完全一致
(evidence/round65/ax_winid_map.py)。因此事件事实与绑定/锁的身份是
同一个 ID 空间,不存在映射桥。

**Known coverage gap (must not be hidden)**: `AXObserverCreate` is per-process;
there is no Windows-style global `SetWinEventHook`. The pid set is enumerated
once at start(), so a process that appears and disappears between enumeration
passes is not observable. This source is therefore strictly weaker than the
Windows global hook and must not be reported as equivalent to it. (The
tracker treats any protocol source as `strong`; that asymmetry is D90's
territory, not something this module may paper over.)

TCC 拒绝(``AXObserverCreate`` 返回 -25211 kAXErrorAPIDisabled)映射为
稳定 ``failure_code``,不是散文。
"""

from __future__ import annotations

import ctypes
import ctypes.util
import queue
import threading

__all__ = ["MacOSAXObserverSource", "AX_ERROR_API_DISABLED",
           "AX_ERROR_NAMES", "LIFECYCLE_LIMITATIONS"]

# 覆盖限制的稳定文本:源在 start() 后原样外露,协商/报告可以直接读它,
# 不必解析散文。见模块 docstring 的 covering gap 说明。
LIFECYCLE_LIMITATIONS = (
    "AXObserver is per-process: only processes enumerated at start are "
    "observed; a process that appears and disappears between enumeration "
    "passes is not observable",
    "this source is strictly weaker than the Windows global "
    "SetWinEventHook source and must not be reported as equivalent",
)

# AXError 稳定码(ApplicationServices/AXError.h)。
AX_ERROR_API_DISABLED = -25211
AX_ERROR_NAMES = {
    -25211: "accessibility_permission_denied",
    -25200: "accessibility_success_unexpected",
    -25201: "accessibility_invalid_element",
    -25202: "accessibility_invalid_observer",
    -25204: "accessibility_not_implemented",
}

_KIND_BY_NOTIFICATION = {
    "AXWindowCreated": "create",
    "AXUIElementDestroyed": "destroy",
    "AXWindowMiniaturized": "hide",
    "AXWindowDeminiaturized": "show",
}

# CFRunLoop 轮询粒度:回调期间源线程只跑这一小段,stop 最多等这么久。
_PUMP_SLICE = 0.05

_CFStringRef = ctypes.c_void_p
_CFRef = ctypes.c_void_p
_AXUIElementRef = ctypes.c_void_p
_AXObserverRef = ctypes.c_void_p


class MacOSAXObserverSource:
    """按 pid 订阅窗口生命周期的原生事件源。

    协议与 ``WindowsEventHookSource`` 相同:``start`` / ``stop`` /
    ``healthy`` / ``stopped`` / ``drain_events``;事件行形如
    ``{"kind": "create"|"destroy"|"hide"|"show", "native_id": "<CGWindowID>",
    "pid": <int>}``,``AXWindowCreated`` 之后立刻给该窗口元素补注册
    ``AXUIElementDestroyed``(否则收不到销毁)。

    ``app_pids_provider``:启动时枚举要订阅的 pid 集合。它返回 pid 列表,
    或 ``[{"pid": n, ...}, ...]``(兼容窗口枚举结果)。
    ``existing_windows_provider``:可选的基线枚举;返回含 ``handle`` /
    ``pid`` 的窗口行,以 ``initial_observed`` 事实入流(不是新 create)。
    """

    # 09 §4.2/§7.4:AXObserver 只按固定 pid 集合订阅,不能证明任意窗口
    # 生命周期连续 —— 跟踪器据此拒绝 strong(coverage_scope 是显式声明,
    # 不从 limitations 文本猜测)。
    coverage_scope = "process-local"

    def __init__(self, *, app_pids_provider, existing_windows_provider=None,
                 max_queue: int = 4096, core_foundation=None,
                 application_services=None):
        self._app_pids_provider = app_pids_provider
        self._existing_windows_provider = existing_windows_provider
        self._queue: queue.Queue = queue.Queue(maxsize=max_queue)
        self._healthy = False
        self._stopped = False
        self.failure = ""
        self.failure_code = ""
        # 覆盖限制:如实外露,供协商层表述(不参与 supported 判定的是
        # tracker —— 这本身是 D90 的议题)。
        self.limitations: list[str] = []
        self._thread = None
        self._ready = threading.Event()
        self._stop_event = threading.Event()
        self._cf = core_foundation
        self._as = application_services
        self._observer_slots: list[dict] = []
        self._destroy_registry: list[tuple[int, object]] = []
        self._callback_ref = None
        self._observed_pids: list[int] = []
        # 逐 PID、逐通知的注册结果(0416 缺口3):注册失败必须保留
        # 事实,不能被后续 limitations 赋值覆盖;能力协商据此降级。
        self.registration_results: list[dict] = []

    # ---- 延迟加载 ----

    def _libs(self):
        if self._cf is not None and self._as is not None:
            return self._cf, self._as
        try:
            cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
            aps = ctypes.CDLL(
                "/System/Library/Frameworks/ApplicationServices.framework"
                "/ApplicationServices")
        except OSError as exc:  # 非 macOS / framework 缺失
            return None, None
        self._bind(cf, aps)
        self._cf, self._as = cf, aps
        return cf, aps

    def _bind(self, cf, aps):
        cf.CFStringCreateWithCString.restype = _CFStringRef
        cf.CFStringCreateWithCString.argtypes = [
            _CFRef, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetCount.argtypes = [_CFRef]
        cf.CFArrayGetValueAtIndex.restype = _CFRef
        cf.CFArrayGetValueAtIndex.argtypes = [_CFRef, ctypes.c_long]
        cf.CFRunLoopGetCurrent.restype = _CFRef
        cf.CFRunLoopGetCurrent.argtypes = []
        cf.CFRunLoopAddSource.argtypes = [_CFRef, _CFRef, _CFStringRef]
        cf.CFRunLoopRunInMode.restype = ctypes.c_int32
        cf.CFRunLoopRunInMode.argtypes = [
            _CFStringRef, ctypes.c_double, ctypes.c_bool]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = [
            _CFStringRef, ctypes.c_char_p, ctypes.c_int64, ctypes.c_uint32]
        cf.CFRelease.argtypes = [_CFRef]
        cf.CFRetain.restype = _CFRef
        cf.CFRetain.argtypes = [_CFRef]
        cf.CFEqual.restype = ctypes.c_bool
        cf.CFEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        aps.AXUIElementCreateApplication.restype = _AXUIElementRef
        aps.AXUIElementCreateApplication.argtypes = [ctypes.c_int32]
        # 缺这条原型时 ctypes 会把 CFStringRef 指针截断成 C int —
        # 在 AXUIElementCopyAttributeValue 内段错误(round-65 实测)。
        aps.AXUIElementCopyAttributeValue.restype = ctypes.c_int32
        aps.AXUIElementCopyAttributeValue.argtypes = [
            _AXUIElementRef, _CFStringRef, ctypes.POINTER(_CFRef)]
        aps.AXObserverCreate.restype = ctypes.c_int32
        aps.AXObserverCreate.argtypes = [
            ctypes.c_int32, ctypes.c_void_p, ctypes.POINTER(_AXObserverRef)]
        aps.AXObserverAddNotification.restype = ctypes.c_int32
        aps.AXObserverAddNotification.argtypes = [
            _AXObserverRef, _AXUIElementRef, _CFStringRef, ctypes.c_void_p]
        aps.AXObserverRemoveNotification.restype = ctypes.c_int32
        aps.AXObserverRemoveNotification.argtypes = [
            _AXObserverRef, _AXUIElementRef, _CFStringRef]
        aps.AXObserverGetRunLoopSource.restype = _CFRef
        aps.AXObserverGetRunLoopSource.argtypes = [_AXObserverRef]
        aps._AXUIElementGetWindow.restype = ctypes.c_int32
        aps._AXUIElementGetWindow.argtypes = [
            _AXUIElementRef, ctypes.POINTER(ctypes.c_uint32)]

    def _cfstr(self, value: str):
        return self._cf.CFStringCreateWithCString(
            None, value.encode(), 0x08000100)

    def _to_py(self, ref) -> str:
        if not ref:
            return ""
        buf = ctypes.create_string_buffer(512)
        if self._cf.CFStringGetCString(ref, buf, 512, 0x08000100):
            return buf.value.decode(errors="replace")
        return ""

    # ---- 生命周期 ----

    def start(self, *, startup_timeout: float = 5.0) -> None:
        if self._stopped:
            raise RuntimeError("event source already stopped")
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._worker, daemon=True,
                                        name="macos-ax-observer")
        self._thread.start()
        if not self._ready.wait(timeout=startup_timeout):
            self._healthy = False
            self.failure_code = self.failure_code or "ax_observer_not_ready"
            self.failure = self.failure or \
                "AXObserver worker did not become ready"

    def _worker(self) -> None:
        cf, aps = self._libs()
        if cf is None:
            self.failure_code = "core_foundation_unavailable"
            self.failure = ("CoreFoundation/ApplicationServices unavailable "
                            "(non-macOS platform)")
            self._ready.set()
            return
        try:
            pids = self._pids()
        except Exception as exc:  # noqa: BLE001
            self.failure_code = "ax_observer_pid_enumeration_failed"
            self.failure = f"pid enumeration failed: {exc}"
            self._ready.set()
            return
        if not pids:
            self.failure_code = "ax_observer_no_processes"
            self.failure = "no on-screen application process to subscribe"
            self._ready.set()
            return
        callback_proto = ctypes.CFUNCTYPE(
            None, _AXObserverRef, _AXUIElementRef, _CFStringRef, ctypes.c_void_p)
        self._callback_ref = callback_proto(self._on_notification)
        failures = []
        for pid in pids:
            rc, observer, app = self._attach(pid)
            if rc != 0:
                failures.append((pid, rc))
                continue
            source = aps.AXObserverGetRunLoopSource(observer)
            cf.CFRunLoopAddSource(cf.CFRunLoopGetCurrent(), source,
                                  self._cfstr("kCFRunLoopDefaultMode"))
            self._observer_slots.append(
                {"pid": pid, "observer": observer, "app": app,
                 "source": source})
            self._observed_pids.append(pid)
        if not self._observer_slots:
            rc = failures[0][1] if failures else 0
            self.failure_code = AX_ERROR_NAMES.get(
                rc, f"ax_observer_create_failed_{rc}")
            self.failure = (f"AXObserverCreate failed for every candidate "
                           f"process (rc={rc})")
            self._ready.set()
            return
        # 覆盖缺口如实记录(见模块 docstring):全局 hook 不存在。
        # 用 extend 而不是重新赋值:``_attach`` 已写入的逐通知注册
        # 失败必须保留(0416 缺口3)。
        self.limitations.extend(LIFECYCLE_LIMITATIONS)
        if failures:
            self.limitations.append(
                f"{len(failures)} candidate process(es) could not be "
                f"subscribed (TCC denial maps to "
                f"{self.failure_code or 'ax_observer_create_failed'})")
        # 健康与就绪只在通知注册 + 基线采集都满足要求后统一设置
        # (0416 缺口2):``_baseline`` 失败时保持不健康并终止初始化。
        if not self._baseline():
            self._healthy = False
            self._ready.set()
            return
        self._healthy = True
        self._ready.set()
        mode = self._cfstr("kCFRunLoopDefaultMode")
        try:
            while not self._stop_event.is_set():
                cf.CFRunLoopRunInMode(mode, _PUMP_SLICE, True)
        except Exception as exc:  # noqa: BLE001
            self._healthy = False
            self.failure_code = "ax_observer_runloop_fault"
            self.failure = (f"run loop fault: {type(exc).__name__}: {exc}")

    def _pids(self) -> list[int]:
        raw = self._app_pids_provider() or []
        pids: list[int] = []
        for item in raw:
            if isinstance(item, int):
                pids.append(item)
            elif isinstance(item, dict) and item.get("pid") is not None:
                pids.append(int(item["pid"]))
        return sorted({p for p in pids if p > 0})

    def _attach(self, pid: int):
        """AXObserverCreate + 应用级通知注册(在 owner 线程调用)。"""
        aps = self._as
        observer = _AXObserverRef()
        rc = aps.AXObserverCreate(pid, self._callback_ref,
                                  ctypes.byref(observer))
        if rc != 0 or not observer:
            return (rc or -25201), None, None
        app = aps.AXUIElementCreateApplication(pid)
        for name in ("AXWindowCreated", "AXWindowMiniaturized",
                     "AXWindowDeminiaturized"):
            add = aps.AXObserverAddNotification(
                observer, app, self._cfstr(name), None)
            self.registration_results.append(
                {"pid": pid, "notification": name, "rc": add,
                 "ok": add == 0})
            if add != 0:
                # 部分通知不可用时仍保留该进程的 create 覆盖,但如实记
                # 限制(不静默降级成"都注册上了")。
                self.limitations.append(
                    f"AXObserverAddNotification({name}) rc={add} for pid {pid}")
        # AXUIElementDestroyed 是**逐元素**通知:start 时已存在的窗口不会
        # 再发 create,必须在这里补注册,否则它们的销毁永远观测不到
        # (round-65 实测:窗口在源启动前就存在时,关闭后零事件)。
        for window in self._ax_windows(app):
            add = aps.AXObserverAddNotification(
                observer, window, self._cfstr("AXUIElementDestroyed"), None)
            self.registration_results.append(
                {"pid": pid, "notification": "AXUIElementDestroyed",
                 "rc": add, "ok": add == 0, "scope": "baseline-window"})
            if add != 0:
                self.limitations.append(
                    f"AXUIElementDestroyed baseline registration rc={add} "
                    f"for pid {pid}")
                continue
            window_id = self._window_id(window)
            if window_id is None:
                continue
            try:
                retained = self._cf.CFRetain(window)
            except Exception:  # noqa: BLE001
                retained = window
            self._destroy_registry.append((window_id, retained))
        return 0, observer, app

    def _ax_windows(self, app) -> list:
        arr = _CFRef()
        try:
            rc = self._as.AXUIElementCopyAttributeValue(
                app, self._cfstr("AXWindows"), ctypes.byref(arr))
        except Exception:  # noqa: BLE001
            return []
        if rc != 0 or not arr:
            return []
        count = self._cf.CFArrayGetCount(arr)
        return [self._cf.CFArrayGetValueAtIndex(arr, i) for i in range(count)]

    def _register_destroy(self, element) -> None:
        """Register AXUIElementDestroyed on one window element.

        The element itself is what the notification later carries, and a
        destroyed element can no longer be asked for its CGWindowID (it
        returns 0), so the id is cached at registration time and resolved
        back by CFEqual at destroy time.
        """
        window_id = self._window_id(element)
        if window_id is None:
            self.limitations.append(
                "window without a resolvable CGWindowID cannot be tracked")
            return
        try:
            retained = self._cf.CFRetain(element)
        except Exception:  # noqa: BLE001
            retained = element
        self._destroy_registry.append((window_id, retained))
        for slot in self._observer_slots:
            try:
                add = self._as.AXObserverAddNotification(
                    slot["observer"], element,
                    self._cfstr("AXUIElementDestroyed"), None)
            except Exception as exc:  # noqa: BLE001
                add = -1
                self.limitations.append(
                    f"AXUIElementDestroyed registration raised for "
                    f"window {window_id}: {type(exc).__name__}")
            if add != 0:
                # 销毁通知注册失败意味着该窗口的 DESTROY 永远收不到:
                # 这不是可静默降级的细节,记为失败事实与注册结果。
                self.limitations.append(
                    f"AXUIElementDestroyed registration rc={add} for "
                    f"window {window_id}")
                self.registration_results.append(
                    {"pid": slot.get("pid"),
                     "notification": "AXUIElementDestroyed",
                     "rc": add, "ok": False, "scope": "create"})

    def _resolve_destroyed(self, element) -> int | None:
        """Map a destroyed notification's element back to its CGWindowID.

        Pointer identity does not survive (the notification hands a fresh
        proxy), but CFEqual does — verified live in round-65: a destroy
        matched exactly the one registered element whose window was closed.
        """
        try:
            for window_id, retained in list(self._destroy_registry):
                if self._cf.CFEqual(element, retained):
                    self._destroy_registry.remove((window_id, retained))
                    return window_id
        except Exception:  # noqa: BLE001
            return None
        return None

    def _baseline(self) -> bool:
        """采集既有窗口基线;失败时保持不健康并返回 False(0416 缺口2)。

        基线是一步"已存在窗口"的证据。采集失败(队列溢出/枚举异常)
        意味着源丢失了初始身份历史,不能继续宣称健康 —— 消费者会基于
        不完整的实例代际做绑定判决。
        """
        if self._existing_windows_provider is None:
            return True
        try:
            for window in self._existing_windows_provider() or []:
                handle = window.get("handle")
                if handle is None:
                    continue
                self._queue.put_nowait({
                    "kind": "initial_observed",
                    "native_id": str(handle),
                    "pid": window.get("pid"),
                    "root_control_id": window.get("root_control_id"),
                    "class_name": window.get("class_name"),
                })
        except queue.Full:
            self._healthy = False
            self.failure_code = "ax_observer_baseline_overflow"
            self.failure = "baseline queue overflow"
            self.limitations.append(
                "baseline capture failed: event queue overflow; initial "
                "window identity history is incomplete")
            return False
        except Exception as exc:  # noqa: BLE001
            self._healthy = False
            self.failure_code = "ax_observer_baseline_failed"
            self.failure = f"baseline enumeration failed: {exc}"
            self.limitations.append(
                "baseline capture failed: initial window identity history "
                "is incomplete")
            return False
        return True

    # ---- 回调(owner 线程) ----

    def _on_notification(self, observer, element, notification, refcon):
        name = self._to_py(notification)
        kind = _KIND_BY_NOTIFICATION.get(name)
        if kind is None:
            return
        if kind == "destroy":
            window_id = self._resolve_destroyed(element)
        else:
            window_id = self._window_id(element)
        if kind == "create" and window_id is not None:
            # 新窗口必须补注册 destroy,否则该窗口的销毁永远收不到。
            self._register_destroy(element)
        if window_id is None:
            # 无法归因到 CGWindowID:不伪造身份,记失败事实。
            self._healthy = False
            self.failure_code = "ax_observer_window_id_unresolved"
            self.failure = (f"{name} carried an element with no resolvable "
                            f"CGWindowID; destroy cannot be attributed")
            return
        row = {"kind": kind, "native_id": str(window_id)}
        try:
            self._queue.put_nowait(row)
        except queue.Full:
            self._healthy = False
            self.failure_code = "ax_observer_queue_overflow"
            self.failure = "event queue overflow (events lost)"

    def _window_id(self, element) -> int | None:
        wid = ctypes.c_uint32(0)
        try:
            rc = self._as._AXUIElementGetWindow(element, ctypes.byref(wid))
        except Exception:  # noqa: BLE001
            return None
        if rc != 0 or not wid.value:
            return None
        return int(wid.value)

    # ---- 停止 ----

    def stop(self) -> dict:
        self._stopped = True
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            try:
                thread.join(timeout=2.0)
            except TypeError:
                thread.join()
        errors = []
        worker_exited = not (thread is not None and thread.is_alive())
        if not worker_exited:
            errors.append("AXObserver worker did not exit on stop")
        if self._failures_registered():
            errors.append(self.failure or "AXObserver reported a fault")
        self._healthy = False
        return {"ok": not errors, "errors": errors,
                "worker_exited": worker_exited,
                "observedPidCount": len(self._observed_pids),
                "limitations": list(self.limitations)}

    def _failures_registered(self) -> bool:
        # start 期失败(start 之后 healthy 为 False 且从未健康)也如实上报。
        return bool(self.failure) and not self._healthy

    # ---- 消费者接口 ----

    @property
    def healthy(self) -> bool:
        thread_alive = self._thread is not None and self._thread.is_alive()
        # 必要通知(AXWindowCreated)注册失败时该 pid 的 create 覆盖并不
        # 存在,不能报告为健康(0416 缺口3)。
        if self._required_registration_failed():
            return False
        return self._healthy and thread_alive

    def _required_registration_failed(self) -> bool:
        """是否有 pid 的 AXWindowCreated 通知没有注册成功。"""
        for pid in self._observed_pids:
            ok = any(
                item["pid"] == pid
                and item["notification"] == "AXWindowCreated"
                and item["ok"]
                for item in self.registration_results)
            if not ok:
                return True
        return False

    @property
    def stopped(self) -> bool:
        return self._stopped

    def drain_events(self) -> list[dict]:
        batch = []
        while True:
            try:
                batch.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return batch


def failures(source) -> list[str]:
    """便捷读取:源的失败码/失败描述(报告用;不含 pid/handle 之外信息)。"""
    code = getattr(source, "failure_code", "")
    text = getattr(source, "failure", "")
    return [part for part in (code, text) if part]
