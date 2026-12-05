"""Compare Windows window inspection methods against a separate Qt fixture."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import math
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from uuid import uuid4

from target.automation.instance_events import WindowsEventHookSource
from target.automation.native_inventory import (
    _uia_from_native, _window_api, inspect_native_windows, native_window_snapshot,
)


METHODS = ("legacy_uia_poll", "native_poll", "native_events")
SCENARIOS = ("same_title", "short_qt_menu", "reopen")
CONTROL_NAME = "EDR GA acceptance control"


def _reader(stream, messages):
    try:
        for line in stream:
            messages.put(json.loads(line))
    finally:
        messages.put(None)


class QtFixture:
    def __init__(self, title):
        self.messages = queue.Queue()
        self.process = subprocess.Popen(
            [sys.executable, "-m", "scripts.windows_window_acceptance", "--fixture", title],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
        )
        threading.Thread(target=_reader, args=(self.process.stdout, self.messages), daemon=True).start()

    def send(self, **message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def receive(self, expected):
        row = self.messages.get(timeout=10)
        if row is None or row.get("event") != expected:
            raise RuntimeError(f"Qt fixture did not report {expected}")
        return row

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        finally:
            self.process.stdin.close()
            self.process.stdout.close()


def _native_class(handle):
    get_class = ctypes.WinDLL("user32").GetClassNameW
    get_class.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    get_class.restype = ctypes.c_int
    name = ctypes.create_unicode_buffer(256)
    if not get_class(handle, name, len(name)):
        raise OSError("Qt fixture window class unavailable")
    return name.value


def serve_fixture(title):
    from PySide6.QtCore import QPoint, Qt, QTimer, qVersion
    from PySide6.QtWidgets import QApplication, QDialog, QMenu, QPushButton, QWidget

    def emit(event, **fields):
        print(json.dumps({"event": event, "at_ns": time.perf_counter_ns(), **fields}), flush=True)

    app = QApplication([])
    root = QWidget()
    root.setWindowTitle(title)
    root.resize(350, 160)
    button = QPushButton(CONTROL_NAME, root)
    button.setAccessibleName(CONTROL_NAME)
    button.setGeometry(16, 16, 260, 40)
    root.show()
    root_id = int(root.winId())
    menu = QMenu(root)
    menu.addAction("Fixture action")
    menu_class = ""
    commands = queue.Queue()
    threading.Thread(target=_reader, args=(sys.stdin, commands), daemon=True).start()
    active = []
    menu_timer = QTimer(root)
    menu_timer.setTimerType(Qt.TimerType.PreciseTimer)
    menu_timer.setSingleShot(True)
    menu_timer.timeout.connect(menu.close)

    def menu_hidden():
        menu_timer.stop()
        emit("closed")

    def dialog(caption, x):
        window = QDialog(root)
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        window.setWindowTitle(caption)
        window.setGeometry(x, 100, 200, 90)
        active.append(window)
        window.show()
        return int(window.winId())

    def clear():
        for widget in active:
            widget.close()
        active.clear()

    def launch(message):
        scenario = message["scenario"]
        began_ns = time.perf_counter_ns()
        if scenario == "short_qt_menu":
            menu.popup(root.mapToGlobal(QPoint(20, 60)))
            handle = int(menu.winId())
            if not menu.isVisible() or _native_class(handle) != menu_class:
                raise RuntimeError("Qt menu did not open on the calibrated native class")
            emit("opened", began_ns=began_ns, handles=[handle], owners={})
            menu_timer.start(message["duration_ms"])
            return
        else:
            handles = [dialog(message["caption"], 100)]
            if scenario == "same_title":
                handles.append(dialog(message["caption"], 350))
            emit("opened", began_ns=began_ns, handles=handles,
                 owners={handle: root_id for handle in handles})

        def close_attempt():
            clear()
            emit("closed")

        if message["duration_ms"] is not None:
            QTimer.singleShot(message["duration_ms"], close_attempt)

    def process_command():
        try:
            message = commands.get_nowait()
        except queue.Empty:
            return
        if message is None:
            app.quit()
        elif message["action"] == "seed":
            emit("seed", handle=dialog(message["caption"], 100))
        elif message["action"] == "reopen":
            old = active[0]
            active.clear()
            old.destroyed.connect(lambda *_: emit("gap"))
            old.close()
        elif message["action"] == "release":
            clear()
        else:
            QTimer.singleShot(message["delay_ms"], lambda: launch(message))

    timer = QTimer(root)
    timer.timeout.connect(process_command)
    timer.start(10)

    def calibrate():
        nonlocal menu_class
        menu.popup(root.mapToGlobal(QPoint(20, 60)))
        if not menu.isVisible():
            raise RuntimeError("Could not calibrate a visible Qt menu")
        menu_class = _native_class(int(menu.winId()))
        menu.close()
        menu.aboutToHide.connect(menu_hidden)
        emit("ready", root=root_id, menu_class=menu_class, qt_version=qVersion())

    QTimer.singleShot(0, calibrate)
    return app.exec()


def legacy_snapshot(pid):
    """Compare with the prior Win32-wrapper plus UIA enrichment and polling."""
    from pywinauto import Desktop

    rows = []
    user32, _, _ = _window_api()
    for window in Desktop(backend="win32").windows(process=pid):
        if not window.is_visible():
            continue
        handle = int(window.handle)
        projection = _uia_from_native(handle)
        if int(projection.handle) != handle or projection.process_id() != pid:
            raise OSError("Legacy projection disagrees with window identity")
        rows.append({"handle": handle, "title": window.window_text(),
                     "class_name": window.class_name(), "process_id": pid,
                     "process_name": None, "owner_handle": user32.GetWindow(handle, 4) or None})
    return rows


def evaluate_observation(result, opened, closed, observed_ns, started_ns, finished_ns, *,
                         gap_clean=True, hook_verified=True):
    observed = {row["handle"]: row.get("owner_handle") for row in result.get("windows", [])}
    expected = set(opened["handles"])
    wrong_owners = any(observed.get(int(handle)) != owner
                       for handle, owner in opened["owners"].items() if int(handle) in observed)
    code = result.get("code")
    if not hook_verified or gap_clean is None:
        outcome = "error"
        code = "event_wakeup_unverified" if not hook_verified else "reopen_inventory_unavailable"
    elif not gap_clean or observed.keys() - expected or wrong_owners:
        outcome = "wrong_window"
    elif result.get("found") and not opened["began_ns"] <= observed_ns < closed["at_ns"]:
        outcome = "stale_window"
    elif expected - observed.keys():
        outcome = "miss" if result.get("code") == "window_wait_timeout" or result.get("found") else "error"
    else:
        outcome = "pass"
    return {"outcome": outcome, "code": code,
            "wait_ms": (finished_ns - started_ns) / 1e6,
            "detection_ms": max(0, observed_ns - opened["at_ns"]) / 1e6 if outcome == "pass" else None,
            "visible_ms": (closed["at_ns"] - opened["at_ns"]) / 1e6}


def _percentile(values, quantile):
    if not values:
        return None
    return round(sorted(values)[math.ceil(quantile * len(values)) - 1], 2)


def summarize(samples):
    outcomes = ("pass", "miss", "wrong_window", "stale_window", "error")
    counts = {key: sum(row["outcome"] == key for row in samples) for key in outcomes}
    return {"trials": len(samples), "outcomes": counts,
            "miss_rate": counts["miss"] / len(samples),
            "wrong_or_stale_rate": (counts["wrong_window"] + counts["stale_window"]) / len(samples),
            **{f"{metric}_p{percent}": _percentile(
                [row[metric] for row in samples if row[metric] is not None], percent / 100)
               for metric in ("wait_ms", "detection_ms") for percent in (50, 95)}}


def probe_controls(handle, pid):
    """Compare control visibility and cost from the same verified native root."""
    from pywinauto.windows.uia_defines import IUIA, property_ids

    def read_wrapper():
        root = _uia_from_native(handle)
        if root.handle != handle or root.process_id() != pid:
            raise ValueError("UIA wrapper root identity mismatch")
        return [item.window_text() for item in root.descendants() if item.process_id() == pid]

    def read_direct():
        definitions = IUIA()
        uia = definitions.iuia
        root = uia.ElementFromHandle(handle)
        if root.CurrentNativeWindowHandle != handle or root.CurrentProcessId != pid:
            raise ValueError("Direct UIA root identity mismatch")
        cache = uia.CreateCacheRequest()
        cache.AddProperty(property_ids["Name"])
        cache.AddProperty(property_ids["ProcessId"])
        found = root.FindAllBuildCache(definitions.tree_scope["descendants"],
                                       definitions.true_condition, cache)
        return [item.CachedName for item in (found.GetElement(i) for i in range(found.Length))
                if item.CachedProcessId == pid]

    results = {}
    for name, read in (("pywinauto_wrapper", read_wrapper), ("direct_uia_cache", read_direct)):
        times = []
        counts = []
        try:
            for _ in range(5):
                started = time.perf_counter_ns()
                controls = read()
                times.append((time.perf_counter_ns() - started) / 1e6)
                counts.append(controls.count(CONTROL_NAME))
        except Exception as exc:
            results[name] = {"ok": False, "error": type(exc).__name__}
        else:
            results[name] = {"ok": all(count == 1 for count in counts), "matches": counts,
                             "p50_ms": _percentile(times, 0.5), "p95_ms": _percentile(times, 0.95)}
    return results


def probe_binding(fixture, caption, pid):
    """Exercise the public inventory and actual exact-HWND lock on the fixture only."""
    from target.automation.windows_pywinauto import WindowsPywinautoBackend

    backend = WindowsPywinautoBackend()
    pattern = f"^{re.escape(caption)}$"
    fixture.send(action="launch", scenario="same_title", caption=caption, delay_ms=0, duration_ms=None)
    handles = set(fixture.receive("opened")["handles"])
    results = []
    try:
        listing = backend.list_windows()
        existence = backend.is_window_open(title_re=pattern)
        waited = backend.wait_window(title_re=pattern, timeout=0)
        public_inventory_ok = all(result.get("ok") is True and {
            row["handle"] for row in result["windows"]
            if row["process_id"] == pid and row["title"] == caption
        } == handles for result in (listing, existence, waited))
        for handle in sorted(handles):
            try:
                connected = backend.connect_window_identity(handle, pid, timeout=1.0)
                if connected.get("ok") is not True:
                    results.append("connect_failed")
                    continue
                if connected.get("handle") != handle or connected.get("pid") != pid:
                    results.append("wrong_window")
                    continue
                result = backend.lock_window(title_re=pattern, pid=pid)
                lock = result.get("lock") or {}
                if lock and (lock.get("handle") != handle or lock.get("pid") != pid):
                    results.append("wrong_window")
                else:
                    results.append("pass" if result.get("ok") is True else "lock_failed")
            finally:
                backend.unlock_window()
        return {"ok": public_inventory_ok and results == ["pass", "pass"],
                "public_inventory_ok": public_inventory_ok, "lock_results": results}
    finally:
        fixture.send(action="release")


class MeasuredHook(WindowsEventHookSource):
    def __init__(self, pid):
        super().__init__(process_id=pid)
        self.ready = False
        self.wakeups = 0
        self.closed_cleanly = False

    def start(self, **kwargs):
        super().start(**kwargs)
        self.ready = self.healthy

    def wait_for_event(self, timeout):
        woke = super().wait_for_event(timeout)
        self.wakeups += int(woke)
        return woke

    def stop(self):
        result = super().stop()
        self.closed_cleanly = result.get("ok") is True and result.get("worker_exited") is True
        return result


def run_acceptance(args):
    import psutil

    title = f"EDR-GA Acceptance {uuid4().hex[:8]}"
    fixture = QtFixture(title)
    try:
        ready = fixture.receive("ready")
        pid = fixture.process.pid
        name = psutil.Process(pid).name()

        def native_snapshot():
            return [row for row in native_window_snapshot(lambda p: name if p == pid else None)
                    if row["process_id"] == pid]

        samples = []
        for method in METHODS:
            for scenario in SCENARIOS:
                for trial in range(args.trials):
                    caption = f"{title} {scenario} {trial}"
                    criteria = ({"class_name": ready["menu_class"]} if scenario == "short_qt_menu"
                                else {"title_re": f"^{re.escape(caption)}$"})
                    snapshot = (lambda: legacy_snapshot(pid)) if method == "legacy_uia_poll" else native_snapshot
                    gap_clean = True
                    if scenario == "reopen":
                        fixture.send(action="seed", caption=caption)
                        old = fixture.receive("seed")["handle"]
                        before = inspect_native_windows(snapshot, **criteria, require_filter=True)
                        fixture.send(action="reopen")
                        fixture.receive("gap")
                        gap = inspect_native_windows(snapshot, **criteria, require_filter=True)
                        gap_clean = None
                        if before.get("ok") and gap.get("ok"):
                            gap_clean = ([r["handle"] for r in before["windows"]] == [old]
                                         and not gap.get("found"))

                    observed_at = [0]

                    def observe():
                        rows = snapshot()
                        observed_at[0] = time.perf_counter_ns()
                        if scenario == "same_title" and sum(r["title"] == caption for r in rows) == 1:
                            return []  # The pair is not fully visible yet.
                        return rows

                    duration = args.menu_ms if scenario == "short_qt_menu" else 800
                    # Move fixture opening across the polling phase between trials.
                    delay = 300 + trial * 83 % 371
                    fixture.send(action="launch", scenario=scenario, caption=caption,
                                 delay_ms=delay, duration_ms=duration)
                    hook = MeasuredHook(pid) if method == "native_events" else None
                    started = time.perf_counter_ns()
                    result = inspect_native_windows(
                        observe, **criteria, require_filter=True, timeout=1.5, interval=args.poll_ms / 1000,
                        event_source=(lambda: hook) if hook is not None else None,
                    )
                    finished = time.perf_counter_ns()
                    opened = fixture.receive("opened")
                    closed = fixture.receive("closed")
                    verified = hook is None or (hook.ready and hook.wakeups > 0 and hook.closed_cleanly)
                    sample = evaluate_observation(result, opened, closed, observed_at[0], started,
                                                  finished, gap_clean=gap_clean, hook_verified=verified)
                    samples.append({"method": method, "scenario": scenario, "trial": trial + 1,
                                    "hook_ready": hook.ready if hook else None,
                                    "event_wakeups": hook.wakeups if hook else None,
                                    "hook_closed": hook.closed_cleanly if hook else None, **sample})
        summary = {method: {scenario: summarize([r for r in samples if r["method"] == method
                                                 and r["scenario"] == scenario])
                            for scenario in SCENARIOS} for method in METHODS}
        binding = probe_binding(fixture, f"{title} exact binding", pid)
        native_ok = (binding["ok"] and
                     all(row["outcome"] == "pass" for row in samples if row["method"] == "native_events"))
        controls = probe_controls(ready["root"], pid) if native_ok else {"status": "window_gate_failed"}
        return {"native_acceptance_passed": native_ok, "trials_per_scenario": args.trials,
                "windows_build": sys.getwindowsversion().build, "qt_version": ready["qt_version"],
                "menu_requested_ms": args.menu_ms, "poll_interval_ms": args.poll_ms,
                "summary": summary, "binding_probe": binding,
                "control_probe": controls, "samples": samples}
    finally:
        fixture.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=10)
    parser.add_argument("--menu-ms", type=int, default=120)
    parser.add_argument("--poll-ms", type=int, default=500)
    parser.add_argument("--output", type=Path, default=Path("windows-window-acceptance.json"))
    parser.add_argument("--fixture", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if sys.platform != "win32" or sys.version_info < (3, 10):
        parser.error("Windows with Python 3.10+ and an interactive desktop is required")
    if args.fixture:
        return serve_fixture(args.fixture)
    if args.trials < 1 or not 20 <= args.menu_ms <= 1000 or not 20 <= args.poll_ms <= 750:
        parser.error("trials must be positive, menu-ms 20–1000, and poll-ms 20–750")
    try:
        report = run_acceptance(args)
    except (OSError, RuntimeError, queue.Empty, ImportError) as exc:
        parser.exit(2, f"Acceptance harness unavailable: {type(exc).__name__}\n")
    try:
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2)
            stream.write("\n")
    except OSError as exc:
        parser.exit(2, f"Could not write acceptance report: {exc}\n")
    print(args.output)
    return 0 if report["native_acceptance_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
