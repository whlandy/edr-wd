"""Opt-in macOS validation of exact window scope with a real AppKit sheet."""

import json
import os
import re
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from target.automation.macos_accessibility import MacOSAccessibilityBackend

pytestmark = pytest.mark.integration


FIXTURE = '''
import json
import sys
from pathlib import Path
from Foundation import NSObject, NSTimer
from AppKit import (NSAlert, NSApplication, NSApplicationActivationPolicyRegular,
                    NSBackingStoreBuffered, NSMakeRect, NSWindow, NSWindowStyleMaskTitled)

title, directory = sys.argv[1:]
base = Path(directory)
app = NSApplication.sharedApplication()
app.setActivationPolicy_(NSApplicationActivationPolicyRegular)

def make_window(x):
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(x, 260, 290, 190), NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
    window.setReleasedWhenClosed_(False)
    window.setTitle_(title)
    window.orderFront_(None)
    return window

windows = [make_window(100), make_window(450)]
windows[0].makeKeyAndOrderFront_(None)
app.activateIgnoringOtherApps_(True)
alert = NSAlert.alloc().init()
alert.setMessageText_("EDR GA boundary modal")
alert.addButtonWithTitle_("Fixture dismiss")

class FixtureController(NSObject):
    def poll_(self, timer):
        for action in ("modal", "reopen"):
            marker = base / (action + ".command")
            if not marker.is_file():
                continue
            marker.unlink()
            if action == "modal":
                alert.beginSheetModalForWindow_completionHandler_(windows[0], None)
            else:
                if windows[0].attachedSheet() is not None:
                    windows[0].endSheet_(windows[0].attachedSheet())
                windows[1].close()
                windows[1] = make_window(450)
            (base / (action + ".done")).touch()

controller = FixtureController.alloc().init()
NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
    0.05, controller, "poll:", None, True)
(base / "handles.json").write_text(json.dumps([window.windowNumber() for window in windows]))
(base / "ready").touch()
app.run()
'''


def wait_for_file(path):
    deadline = time.monotonic() + 7
    while time.monotonic() < deadline:
        if path.is_file():
            return
        time.sleep(0.05)
    pytest.fail(f"AppKit fixture did not report {path.name}")


def test_macos_same_title_windows_scope_sheet_and_reject_old_handle(tmp_path):
    if sys.platform != "darwin" or os.environ.get("EDR_WD_GENERIC_PRODUCT_E2E") != "1":
        pytest.skip("requires an interactive macOS desktop and EDR_WD_GENERIC_PRODUCT_E2E=1")
    pytest.importorskip("AppKit")
    fixture = tmp_path / "fixture.py"
    fixture.write_text(FIXTURE, encoding="utf-8")
    title = f"EDR-GA Boundary {uuid4().hex[:8]}"
    process = subprocess.Popen([sys.executable, str(fixture), title, str(tmp_path)])
    try:
        wait_for_file(tmp_path / "ready")
        sheet_owner, sibling = json.loads((tmp_path / "handles.json").read_text())
        backend = MacOSAccessibilityBackend()

        def fixture_handles():
            result = backend.list_windows()
            assert result.get("ok") is True
            return {row["handle"] for row in result["windows"]
                    if row.get("pid") == process.pid and row.get("window_title") == title
                    and row.get("handle") is not None}

        assert fixture_handles() == {sheet_owner, sibling}
        (tmp_path / "modal.command").touch()
        wait_for_file(tmp_path / "modal.done")
        for handle in (sheet_owner, sibling):
            connection = backend.connect_window_identity(handle, process.pid)
            assert connection.get("ok") is True and connection.get("handle") == handle
            tree = backend.dump_tree(window_title_re=f"^{re.escape(title)}$", max_depth=7)
            assert tree.get("ok") is True and tree.get("count", 0) > 0, "expected a scoped control tree"
            sees_dismiss = any(row.get("role") == "AXButton"
                               and "Fixture dismiss" in str(row.get("text") or "")
                               for row in tree["controls"])
            assert sees_dismiss is (handle == sheet_owner), "the sheet must appear only on its owner"

        (tmp_path / "reopen.command").touch()
        wait_for_file(tmp_path / "reopen.done")
        after = fixture_handles()
        assert len(after) == 2 and sheet_owner in after and sibling not in after
        assert backend.connect_window_identity(sibling, process.pid).get("ok") is False
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
