"""Round-69 (0416): macOS lifecycle source honesty — baseline and registration.

Three issues were reported against ``MacOSAXObserverSource`` after the AXObserver
source landed (round-65/66):

1. [P1, tracker] undeclared/misspelled coverage scope was granted strong —
   covered in ``test_instance_tracker_coverage_scope_r66.py``.
2. [P1] ``_baseline()`` set failure state internally, then the worker
   unconditionally executed ``_healthy = True``. A source that lost its
   initial window evidence still looked healthy, so consumers could build
   identity history on an incomplete base.
3. [P2] notification-registration failures were appended to ``limitations``
   but ``_attach`` still counted the pid as subscribed, and the worker then
   *overwrote* ``limitations`` wholesale (``list(...)``), discarding those
   failure facts. A pid could be reported observed while its required
   ``AXWindowCreated`` notification was never registered.

These tests drive the real class with a fake CoreFoundation/ApplicationServices
layer (same pattern as round-65's TCC test) so no real AXObserver is needed.
"""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from target.automation.macos_instance_events import MacOSAXObserverSource  # noqa: E402


class _FakeAS:
    """Minimal ApplicationServices stand-in.

    ``add_rcs`` maps notification name -> return code, so a test can make a
    specific registration fail.  ``windows`` is what AXWindows exposes.
    """

    def __init__(self, *, add_rcs=None, windows=None):
        self.add_rcs = dict(add_rcs or {})
        self.add_calls: list[tuple] = []
        self._windows = list(windows or [])
        self.AXUIElementCreateApplication = staticmethod(lambda pid: 1)
        self.AXObserverCreate = staticmethod(self._create)
        self.AXObserverGetRunLoopSource = staticmethod(lambda *a: 1)
        self.AXUIElementCopyAttributeValue = staticmethod(self._copy)
        self._AXUIElementGetWindow = staticmethod(self._winid)

    def _create(self, pid, callback, out):
        # AXObserverCreate fills an out-param; an empty ref is rejected by
        # _attach as "no observer". ``out`` is a byref() CArgObject.
        ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p))[0] = 7
        return 0

    def _copy(self, app, attr, out):
        # Successful empty AXWindows enumeration. (The r73 slice makes a
        # rc!=0 result an explicit scope="enumeration" failure fact — the
        # old -25205 shortcut would now surface as one and trip the
        # all-ok assertion below; r73 covers the failure shape directly.)
        # ``out`` is a single POINTER(c_void_p) slot: store a sentinel, not
        # an array object. CFArrayGetCount below is hardcoded to 0, i.e. an
        # empty array, which is what an empty AXWindows means here.
        ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p))[0] = 0xA
        return 0

    def _winid(self, element, out):
        return 0

    def AXObserverAddNotification(self, observer, element, name, refcon):
        # ``name`` is a CFString ref; _cfstr in the fake returns (name, tag).
        label = name[0] if isinstance(name, tuple) else name
        self.add_calls.append((element, label))
        return self.add_rcs.get(label, 0)


class _FakeCF:
    CFStringCreateWithCString = staticmethod(
        lambda alloc, data, enc: (data.decode(), 0))
    CFRunLoopGetCurrent = staticmethod(lambda: 1)
    CFRunLoopAddSource = staticmethod(lambda *a: None)
    CFRunLoopRunInMode = staticmethod(lambda *a: 0)
    CFStringGetCString = staticmethod(lambda *a: False)
    CFRelease = staticmethod(lambda *a: None)
    CFRetain = staticmethod(lambda ref: ref)
    CFEqual = staticmethod(lambda a, b: a == b)
    CFArrayGetCount = staticmethod(lambda *a: 0)
    CFArrayGetValueAtIndex = staticmethod(lambda *a: 0)


def _source(*, add_rcs=None, windows=None, baseline_provider=None, max_queue=4096):
    source = MacOSAXObserverSource(
        app_pids_provider=lambda: [4242],
        existing_windows_provider=baseline_provider,
        max_queue=max_queue,
    )
    fake_as = _FakeAS(add_rcs=add_rcs, windows=windows)
    source._cf = _FakeCF
    source._as = fake_as
    return source, fake_as


def _run(source, timeout=3.0):
    source.start(startup_timeout=timeout)
    try:
        return source
    finally:
        # Leave the source running for assertions that read ``healthy``.
        pass


# ---- issue 2: baseline failure must not be reported healthy ----------------

def test_baseline_enumeration_failure_keeps_source_unhealthy():
    """A baseline that raises must leave the source unhealthy (issue 2)."""

    def boom():
        raise RuntimeError("enumeration exploded")

    source, _ = _source(baseline_provider=boom)
    source.start(startup_timeout=3.0)
    try:
        assert source.healthy is False, (
            "baseline failure was overwritten by an unconditional "
            "_healthy = True (0416 issue 2)")
        assert source.failure_code == "ax_observer_baseline_failed"
        joined = " ".join(source.limitations).lower()
        assert "baseline" in joined
    finally:
        source.stop()


def test_baseline_queue_overflow_keeps_source_unhealthy():
    """Baseline overflow is a lost-evidence failure, not a health state."""

    # max_queue=1 but the baseline offers two windows -> second put raises.
    def two_windows():
        return [{"handle": 10, "pid": 4242}, {"handle": 11, "pid": 4242}]

    source, _ = _source(baseline_provider=two_windows, max_queue=1)
    source.start(startup_timeout=3.0)
    try:
        assert source.healthy is False
        assert source.failure_code == "ax_observer_baseline_overflow"
    finally:
        source.stop()


def test_successful_baseline_keeps_source_healthy():
    """Control: a baseline that works must not be downgraded by the fix."""

    def one_window():
        return [{"handle": 10, "pid": 4242}]

    source, _ = _source(baseline_provider=one_window)
    source.start(startup_timeout=3.0)
    try:
        assert source.failure_code == ""
        assert source.healthy is True
    finally:
        source.stop()


# ---- issue 3: registration results are kept, required failure refuses ------

def test_registration_results_are_recorded_per_pid_and_notification():
    source, fake_as = _source()
    source.start(startup_timeout=3.0)
    try:
        names = {item["notification"] for item in source.registration_results}
        assert "AXWindowCreated" in names
        assert "AXWindowMiniaturized" in names
        assert "AXWindowDeminiaturized" in names
        assert all(item["pid"] == 4242 for item in source.registration_results)
        assert all(item["ok"] for item in source.registration_results)
    finally:
        source.stop()


def test_required_notification_failure_marks_source_unhealthy():
    """If AXWindowCreated never registers, the pid is not really observed."""
    source, _ = _source(add_rcs={"AXWindowCreated": -25204})
    source.start(startup_timeout=3.0)
    try:
        assert source.healthy is False, (
            "a pid whose AXWindowCreated registration failed was counted as "
            "observed (0416 issue 3)")
        assert any(
            item["notification"] == "AXWindowCreated" and not item["ok"]
            for item in source.registration_results)
    finally:
        source.stop()


def test_registration_limitations_survive_worker_overwrite():
    """Registration failures must not be erased by the worker's limitations."""
    source, _ = _source(add_rcs={"AXWindowMiniaturized": -25204})
    source.start(startup_timeout=3.0)
    try:
        joined = " ".join(source.limitations)
        assert "AXObserverAddNotification(AXWindowMiniaturized)" in joined, (
            "per-notification registration failure was lost when the worker "
            "reassigned limitations (0416 issue 3)")
        # The static coverage caveats must still be present too.
        assert "AXObserver is per-process" in joined
        # Optional-notification failure alone does not make the required
        # create coverage disappear.
        assert source.healthy is True
    finally:
        source.stop()
