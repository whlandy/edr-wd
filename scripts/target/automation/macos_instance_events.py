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

# 复审 D2:微秒级进程 start-time 来自 proc_pidinfo(PROC_PIDTBSDINFO)——
# struct proc_bsdinfo **同时**有 pbi_start_tvsec 与 pbi_start_tvusec(SDK
# sys/proc_info.h;Apple XNU 内核在 proc_fill_proc_bsdinfo 里填微秒字段)。
# 取 sec*1e6 + usec 作代际指纹,修 C2 暴露的秒级精度缺口。
_PROC_PID_TBSDINFO = 3


class _ProcBsdInfo(ctypes.Structure):
    """镜像 SDK sys/proc_info.h 的 struct proc_bsdinfo(136 字节;仅取
    start-time 两字段,余字段按布局占位以保持 offset 正确)。"""

    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),   # MAXCOMLEN
        ("pbi_name", ctypes.c_char * 32),   # 2*MAXCOMLEN
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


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
        # 窗口枚举失败的显式事实(v4 §7.1 切片1,已预批准):rc≠0/异常
        # 不得按「零窗口」处理,出域判定消费这里的事实。
        self.enumeration_failures: list[str] = []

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
        # 枚举失败是一等失败事实(v4 §7.1 切片1):rc≠0/异常不是「零
        # 窗口」(0416 缺口1 的 macOS 侧),出域判定消费这条事实。
        windows, enum_rc = self._ax_windows(app)
        if enum_rc != 0:
            self.enumeration_failures.append(
                f"AXWindows enumeration failed for pid {pid} "
                f"(rc={enum_rc})")
            self.registration_results.append(
                {"pid": pid, "notification": "AXWindows",
                 "rc": enum_rc, "ok": False, "scope": "enumeration"})
            self.limitations.append(
                f"AXWindows enumeration failed for pid {pid} "
                f"(rc={enum_rc}); baseline windows are unknown, not zero")
            # 应用级 create 覆盖仍在:这是窗级事实,消费端按事实降级,
            # 不假装枚举完整。
            return 0, observer, app
        # 成功路径:``windows`` 是 owned CFArray(第九轮 P2-4)——窗元素
        # 是借用的,注册与身份解析必须在数组存活期间同步完成,消费完
        # 只 release 数组(retained 元素已在循环内 CFRetain,存活权
        # 归注册表)。
        try:
            for window in self._cf_array_items(windows):
                add = aps.AXObserverAddNotification(
                    observer, window, self._cfstr("AXUIElementDestroyed"), None)
                window_id = self._window_id(window)
                if window_id is None:
                    # ID 不可解析:无法证明这次注册属于哪个窗口 ——
                    # 「注册成功」不能冒充「该窗口已获销毁覆盖」(v2 复审
                    # P1-1):只记一条失败事实(rc 保留真实 OS 返回值),不静默
                    # continue,也不留「ok=True 但无窗身份」的歧义事实。
                    self.registration_results.append(
                        {"pid": pid, "notification": "AXUIElementDestroyed",
                         "rc": add, "ok": False, "scope": "baseline-window",
                         "window_instance": None,
                         "failure": "window_identity_unresolvable"})
                    self.limitations.append(
                        f"baseline window without a resolvable CGWindowID "
                        f"for pid {pid}")
                    continue
                self.registration_results.append(
                    {"pid": pid, "notification": "AXUIElementDestroyed",
                     "rc": add, "ok": add == 0, "scope": "baseline-window",
                     # 注册结果关联到具体窗口身份(v2 复审 P1-1)。
                     "window_instance": str(window_id)})
                if add != 0:
                    self.limitations.append(
                        f"AXUIElementDestroyed baseline registration rc={add} "
                        f"for pid {pid}")
                    continue
                try:
                    retained = self._cf.CFRetain(window)
                except Exception:  # noqa: BLE001
                    retained = window
                self._destroy_registry.append((window_id, retained))
        finally:
            self._release_window_array(windows)
        return 0, observer, app

    def _ax_windows(self, app) -> tuple[list, int]:
        """窗口枚举三态:(windows, rc)。rc=0 且返回**有效且长度为 0 的
        数组** = 合法的零窗口;rc≠0,或 rc=0 但 out 为空指针(没有拿到
        有效枚举结果),= 枚举失败(TCC/属性缺失/异常/未产出结果),不得
        按「无窗口」处理(v4 §7.1 切片1;0416 缺口1 的 macOS 侧)。合成
        码 -26001(调用异常)/-26002(读取失败)/-26003(rc=0 但 out 为空
        指针)是模块内部枚举故障码,不冒充 AXError 语义。

        所有权(第九轮 P2-4):rc=0 时第一元素是**owned CFArray**——
        调用方消费完**必须** CFRelease(数组里的窗元素是借用的,只在
        数组存活期间有效);失败时是 Python list(无 owned 引用,release
        是 no-op)。释放由 ``_release_window_array`` 统一做。"""
        arr = _CFRef()
        attribute = None
        try:
            attribute = self._cfstr("AXWindows")
            rc = self._as.AXUIElementCopyAttributeValue(
                app, attribute, ctypes.byref(arr))
        except Exception:  # noqa: BLE001
            return [], -26001
        finally:
            if attribute:
                try:
                    self._cf.CFRelease(attribute)
                except Exception:  # noqa: BLE001
                    pass
        if rc != 0:
            # 非零 rc = 明确的枚举失败(TCC 拒绝/属性缺失等)。
            return [], rc
        if not arr:
            # rc==0 但 out 参数为空指针:没有拿到有效枚举结果。这**不是**
            # 「零窗口」——零窗口必须是"有效且长度为 0 的数组"。rc=0+NULL
            # 记为一等失败事实,不得当成无窗口(0416 缺口1 的 rc=0 侧)。
            return [], -26003
        try:
            self._cf.CFArrayGetCount(arr)
            return (arr, 0)
        except Exception:  # noqa: BLE001
            self._release_window_array(arr)
            return [], -26002

    def _cf_array_items(self, arr) -> list:
        """把 ``_ax_windows`` 成功路径的 owned CFArray 物化成 Python
        列表(元素是借用的,只在 ``arr`` 存活期间有效;调用方须在数组
        存活期间消费完再 ``_release_window_array``)。Python list(失败
        路径/测试替身)直接透传。"""
        if isinstance(arr, list):
            return arr
        return [self._cf.CFArrayGetValueAtIndex(arr, i)
                for i in range(self._cf.CFArrayGetCount(arr))]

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
            self.registration_results.append(
                {"pid": None, "notification": "AXUIElementDestroyed",
                 "rc": 0, "ok": False, "scope": "create",
                 "window_instance": None,
                 "failure": "window_identity_unresolvable"})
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
                     "rc": add, "ok": False, "scope": "create",
                     "window_instance": str(window_id)})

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

    # ---- (A) 口径派发前身份重验(复审 D1–D6;v4.6 §7 计划项 1) ----
    #
    # 说明:这是 v4.6 (A) 分支的**原语**,本轮只交付原语 + 离线反例守卫;
    # **未**接入公共授予路径(instance_tracker / binding / server.py 均未改,
    # 复审 D3:public capability、binding 门、导出行为不变)。

    def _proc_pidinfo(self):
        """``proc_pidinfo`` 句柄(在 libSystem;延迟绑定,失败返 None)。"""
        try:
            func = ctypes.CDLL(None).proc_pidinfo
        except Exception:  # noqa: BLE001
            return None
        func.restype = ctypes.c_int32
        func.argtypes = [ctypes.c_int32, ctypes.c_int32, ctypes.c_void_p,
                         ctypes.c_void_p, ctypes.c_int32]
        return func

    def process_start_time_us(self, pid: int) -> int | None:
        """微秒级进程 start-time(代际指纹)。``None`` = 读取失败(不冒充 0)。

        复审 D2:用 ``proc_pidinfo(PROC_PIDTBSDINFO)`` 同时取
        ``pbi_start_tvsec`` 与 ``pbi_start_tvusec``(二者都在 struct
        proc_bsdinfo;内核填微秒字段),组合成 sec*1e6+usec。
        """
        func = self._proc_pidinfo()
        if func is None:
            return None
        size = ctypes.sizeof(_ProcBsdInfo)
        info = _ProcBsdInfo()
        try:
            ret = func(int(pid), _PROC_PID_TBSDINFO, 0,
                        ctypes.byref(info), ctypes.c_int32(size))
        except Exception:  # noqa: BLE001
            return None
        # ret < 0 => 出错;0 <= ret < size => 缓冲被截断,微秒字段不可信。
        if ret < size:
            return None
        return (int(info.pbi_start_tvsec) * 1_000_000
                + int(info.pbi_start_tvusec))

    def _release_window_array(self, windows) -> None:
        """Release the CFArray returned by a ``_ax_windows`` enumeration.

        ``windows`` is either the owned CFArray (``rc == 0``) or a Python
        list of *borrowed* window elements (``rc != 0`` => failure, nothing
        to release). Releasing the array is safe only because the borrowed
        elements were consumed synchronously while the array was alive;
        this must NOT be called after the list has outlived the array.
        """
        if isinstance(windows, list):
            return
        cf = self._cf
        if cf is None or windows is None:
            return
        try:
            cf.CFRelease(windows)
        except Exception:  # noqa: BLE001
            pass

    def _retained_window_match(self, pid: int, window_id: int, retained):
        """枚举 ``pid`` 的窗,找 ``CGWindowID == window_id`` 的窗,``CFEqual``
        其当前元素 vs 保留元素。返回 ``(match, reason)``。

        判定**只**用保留元素 CFEqual + CGWindowID——**不**用标题/几何/进程名
        (那是 §8 红线禁止的 M4 推断)。任一步枚举失败/空/无匹配/CFEqual 异常
        一律 ``(False, reason)``(复审:查询异常/空结果/权限失败均不通过)。

        CF 所有权(第九轮 P2):本方法**只**创建两个 owned 引用——``app`` 元素
        与(经 ``_ax_windows`` 间接)的窗口数组——并用后释放。数组里的窗元素
        是**借用**的(不 owned,不能直接 release),``_window_id``/``CFEqual``
        都在数组仍存活期间同步完成,随后**只** CFRelease 数组。
        """
        cf, _aps = self._libs()
        if cf is None:
            return False, "backend_unavailable"
        app = self._as.AXUIElementCreateApplication(int(pid))
        try:
            windows, enum_rc = self._ax_windows(app)
        finally:
            try:
                cf.CFRelease(app)
            except Exception:  # noqa: BLE001
                pass
        if enum_rc != 0:
            return False, "window_enumeration_failed"
        try:
            for el in self._cf_array_items(windows):
                if self._window_id(el) == window_id:
                    try:
                        eq = cf.CFEqual(el, retained)
                    except Exception:  # noqa: BLE001
                        return False, "cf_equal_failed"
                    return (bool(eq), "" if eq else "cf_equal_mismatch")
        finally:
            self._release_window_array(windows)
        return False, "window_not_found"

    def revalidate_retained(self, retained, *, expected_pid,
                            expected_window_id, expected_start_time_us):
        """(A) 口径派发前身份重验原语。返回 ``(alive, reason)``。

        **只证明派发前一刻**保留引用仍指同一活窗;对「重验→实际输入」之间的
        竞争**不作**保证(那由调用方 C/D 时序 + unknown 禁重试兜底——见 §7
        D6)。任一步失败一律 ``alive=False``。

        参数
        ----
        retained: 绑定时 ``CFRetain`` 的 AXUIElement。**生命周期归绑定器所有**
            (与 ``_register_destroy`` 一致);本方法只 ``CFEqual`` 比较,**不释放**
            (复审:资源归属明确)。
        expected_pid / expected_window_id / expected_start_time_us: 绑定时记
            下的 pid、CGWindowID、微秒级 start-time(= ``process_start_time_us``)。

        判定(全部成立才 ``alive=True``,否则给拒绝码)
        --------------------------------------------
        0. **绑定代际有效性**(第九轮 P1-1):``expected_start_time_us`` 必须
           是**有效值**才准参与相等判定——绑定时未取得 start-time(None)
           时 ``None == None`` 会错误放行,故先拒 ``pid_generation_
           unavailable``。缺失身份不参与相等判定。
        1. **进程代际(查询前)**:``process_start_time_us(expected_pid)`` 读取
           **必须成功**(返 None = 查询异常/权限/截断 → 拒 ``pid_generation_
           read_failed``,查询失败 ≠ 代际相符),且值 == 绑定值
           (进程死 / 被复用→start-time 变→拒 ``pid_generation_mismatch``)。
        2. **窗身份**:存在 ``CGWindowID == expected_window_id`` 的窗,且其当前
           元素 ``CFEqual`` 保留元素。
        3. **进程代际(查询后)**:再读一次,读取须成功(None → 拒
           ``pid_generation_read_failed``),且仍 == 绑定值**且**与查询前一致
           (进程在查询中途死/换→拒 ``pid_generation_mismatch``;复审:前后
           读取并一致)。
        """
        pid = int(expected_pid)
        # 绑定代际有效性:None 不参与相等判定(否则 None==None 双读失败
        # 会穿过两道检查)。
        if expected_start_time_us is None:
            return False, "pid_generation_unavailable"
        gen_pre = self.process_start_time_us(pid)
        if gen_pre is None:
            # 查询失败不是「代际相符」——拒绝,绝不按未变化放行。
            return False, "pid_generation_read_failed"
        if gen_pre != expected_start_time_us:
            return False, "pid_generation_mismatch"
        match, reason = self._retained_window_match(
            pid, int(expected_window_id), retained)
        if not match:
            return False, reason
        gen_post = self.process_start_time_us(pid)
        if gen_post is None:
            return False, "pid_generation_read_failed"
        if gen_post != expected_start_time_us or gen_post != gen_pre:
            return False, "pid_generation_mismatch"
        return True, ""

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
