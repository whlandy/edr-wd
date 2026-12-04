"""Windows native inventory and event-assisted waiting without UIA or a live desktop."""

import pytest

from target.automation import native_inventory as inventory

pytestmark = pytest.mark.unit


def test_native_inventory_keeps_same_title_handles_and_immediate_owner(monkeypatch):
    main, popup, cloaked, vanished = range(0x100010001, 0x100010005)
    pid_reads = {}

    class User32:
        def EnumWindows(self, callback, _):
            return all(callback(handle, None) for handle in (main, popup, cloaked, vanished))

        def GetForegroundWindow(self):
            return popup

        def IsWindowVisible(self, handle):
            return True

        def GetWindowThreadProcessId(self, handle, pid):
            pid_reads[handle] = pid_reads.get(handle, 0) + 1
            pid._obj.value = 42
            return 0 if handle == vanished and pid_reads[handle] == 2 else 7

        def GetWindowTextLengthW(self, handle):
            return len("Settings")

        def GetWindowTextW(self, handle, buf, size):
            buf.value = "Settings"
            return len(buf.value)

        def GetClassNameW(self, handle, buf, size):
            buf.value = "QtPopup" if handle == popup else "QtWindow"
            return len(buf.value)

        def GetWindowRect(self, handle, rect):
            rect._obj.right = 800
            rect._obj.bottom = 600
            return True

        def GetWindow(self, handle, flag):
            assert flag == 4  # GW_OWNER
            return main if handle == popup else None

        def GetDlgCtrlID(self, handle):
            return 0

        def IsWindowEnabled(self, handle):
            return True

    def dwm(handle, attr, result, size):
        result._obj.value = int(handle == cloaked)
        return 0

    monkeypatch.setattr(inventory, "_window_api", lambda: (User32(), lambda fn: fn, dwm))
    queried_pids = []

    def process_name(pid):
        queried_pids.append(pid)
        return "EDRClient.exe"

    def snapshot():
        return inventory.native_window_snapshot(process_name)

    result = inventory.inspect_native_windows(snapshot, title_re="^settings$",
                                              process_name="edrclient.EXE", require_filter=True)
    assert result["found"] is True
    assert [row["handle"] for row in result["windows"]] == [main, popup]
    assert result["windows"][1]["owner_handle"] == main
    assert result["windows"][1]["foreground"] is True
    assert result["windows"][1]["class_name"] == "QtPopup"
    assert queried_pids == [42]


def test_wait_rechecks_on_events_and_only_returns_live_match(monkeypatch):
    now = [0.0]
    observed = []
    monkeypatch.setattr(inventory.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(inventory.time, "sleep", lambda _: pytest.fail("should wake on event"))

    class Stream:
        healthy = True
        stopped = False

        def start(self, *, startup_timeout):
            assert startup_timeout <= 0.25

        def wait_for_event(self, timeout):
            assert timeout == 0.5
            now[0] += 0.02

        def stop(self):
            self.stopped = True

    stream = Stream()

    def snapshot():
        observed.append(now[0])
        # The first event represents a popup that closed before sampling.
        # The second represents a fresh matching window after reopening.
        if len(observed) < 3:
            return []
        return [{"title": "Settings", "class_name": "QtPopup",
                 "process_name": "EDRClient.exe", "handle": 44}]

    result = inventory.inspect_native_windows(snapshot, title_re="Settings", require_filter=True,
                                              timeout=1, interval=0.5, event_source=lambda: stream)
    assert result["windows"][0]["handle"] == 44
    assert observed == [0.0, 0.02, 0.04]
    assert stream.stopped


def test_wait_falls_back_to_bounded_polling_if_hook_unavailable(monkeypatch):
    now = [0.0]
    delays = []
    monkeypatch.setattr(inventory.time, "monotonic", lambda: now[0])

    def sleep(delay):
        delays.append(delay)
        now[0] += delay

    monkeypatch.setattr(inventory.time, "sleep", sleep)

    class UnavailableStream:
        healthy = False
        stopped = False

        def start(self, **kwargs):
            pass

        def stop(self):
            self.stopped = True

    stream = UnavailableStream()
    result = inventory.inspect_native_windows(lambda: [], title_re="Settings", require_filter=True,
                                              timeout=0.1, interval=2, event_source=lambda: stream)
    assert result["code"] == "window_wait_timeout"
    assert delays == [0.1]
    assert stream.stopped


def test_failed_inventory_and_unknown_process_do_not_report_absence():
    def failed_snapshot():
        raise OSError("test inventory failure")

    unavailable = inventory.inspect_native_windows(failed_snapshot, title_re="Settings",
                                                    require_filter=True)
    unknown = inventory.inspect_native_windows(
        lambda: [{"title": "Settings", "process_name": None}], title_re="Settings",
        process_name="EDRClient.exe", require_filter=True,
    )
    assert unavailable["ok"] is False and unavailable["code"] == "window_inventory_unavailable"
    assert unknown["ok"] is False and unknown["code"] == "window_process_unavailable"
