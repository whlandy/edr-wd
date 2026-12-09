"""Guard (v4 §7.1, pre-approved fact-collection slice) for the macOS
lifecycle source's registration facts.

Scope, exactly as pre-approved by the v3 re-review: registration records
carry the window-instance identity, and a window-enumeration failure is an
EXPLICIT failure fact rather than "zero windows".  This slice does NOT grant
strong_scoped, does NOT touch the binding gate, and does NOT open v3 — it
only makes the facts complete enough that the capability-granting protocol
can consume them.

Reverting the fact shape turns these red:

  * every baseline destroy-registration fact carries ``window_instance``
    (the CGWindowID as str) — a registration result without a window
    identity is the v2-review P1-1;
  * an unresolvable window ID is a recorded failure fact
    (``failure: window_identity_unresolvable``), not a silent continue;
  * an AXWindows enumeration failure (rc != 0, or the call raising) is an
    explicit ``scope="enumeration"`` registration fact with ``ok: False`` —
    never conflated with a genuinely empty window list;
  * the app-level create coverage survives a window-level enumeration
    failure (a window-level fact must not erase it).

Same fake-CF/AS pattern as ``test_macos_lifecycle_honesty_r69.py``; no real
AXObserver is involved.
"""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from target.automation.macos_instance_events import MacOSAXObserverSource  # noqa: E402


class _FakeAS:
    """ApplicationServices stand-in; windows/wins are per-test scripted."""

    SENTINEL = 0xA

    def __init__(self, *, windows, win_ids, copy_rc=0, copy_exc=False,
                 null_out=False, add_rcs=None):
        self._windows = list(windows)
        self._last_array = ()
        self._win_ids = dict(win_ids)
        self._copy_rc = copy_rc
        self._copy_exc = copy_exc
        self._null_out = null_out
        self._add_rcs = dict(add_rcs or {})
        self.AXUIElementCreateApplication = staticmethod(lambda pid: 1)
        self.AXObserverCreate = staticmethod(self._create)
        self.AXObserverGetRunLoopSource = staticmethod(lambda *a: 1)
        self.AXUIElementCopyAttributeValue = staticmethod(self._copy)
        self._AXUIElementGetWindow = staticmethod(self._winid)

    def _create(self, pid, callback, out):
        ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p))[0] = 7
        return 0

    def _copy(self, app, attr, out):
        if self._copy_exc:
            raise RuntimeError("AXWindows enumeration exploded")
        if attr[0] == "AXWindows":
            # A ctypes c_void_p out-slot cannot hold a c_void_p array
            # (assigning one raises TypeError, which production code would
            # read as an enumeration fault).  Park the array on the AS side
            # and hand back a sentinel; the paired fake CF reads it.
            # copy_rc applies to AXWindows too: rc != 0 simulates an
            # enumeration fault (the v4 slice's explicit-failure shape).
            # null_out simulates rc==0 but the out-pointer never got filled
            # (no valid enumeration result) — the P1 of the v4 re-review.
            self._last_array = tuple(self._windows)
            if self._null_out:
                ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p))[0] = None
            else:
                ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p))[0] = self.SENTINEL
        return self._copy_rc

    def _winid(self, element, out):
        wid = self._win_ids.get(element)
        if wid is None:
            return -25211
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint32))[0] = wid
        return 0

    def AXObserverAddNotification(self, observer, element, name, refcon):
        # ``name`` is the fake _cfstr tuple (label, tag).
        label = name[0] if isinstance(name, tuple) else name
        return self._add_rcs.get(label, 0)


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
    # Array accessors are wired after the class: the out-slot can only carry
    # a sentinel pointer, so the scripted array lives on the _FakeAS side.


_CURRENT_AS = None


def _cf_count(arr):
    assert arr.value == _FakeAS.SENTINEL, "unexpected array pointer"
    return len(_CURRENT_AS._last_array)


def _cf_get(arr, i):
    assert arr.value == _FakeAS.SENTINEL
    return _CURRENT_AS._last_array[i]


_FakeCF.CFArrayGetCount = staticmethod(_cf_count)
_FakeCF.CFArrayGetValueAtIndex = staticmethod(_cf_get)


def _source(*, windows=(), win_ids=None, copy_rc=0, copy_exc=False,
            null_out=False):
    global _CURRENT_AS
    source = MacOSAXObserverSource(app_pids_provider=lambda: [4242])
    source._cf = _FakeCF
    fake_as = _FakeAS(windows=windows, win_ids=win_ids or {},
                      copy_rc=copy_rc, copy_exc=copy_exc, null_out=null_out)
    _CURRENT_AS = fake_as
    source._as = fake_as
    return source


def _baseline_facts(source):
    return [r for r in source.registration_results
            if r["notification"] == "AXUIElementDestroyed"
            and r.get("scope") == "baseline-window"]


def test_baseline_registration_facts_carry_the_window_instance():
    """Each baseline destroy-registration fact must name its window."""
    source = _source(windows=[11, 12], win_ids={11: 4401, 12: 4402})
    source.start(startup_timeout=3.0)
    try:
        baseline = _baseline_facts(source)
        assert len(baseline) == 2, (
            "one destroy-registration fact per baseline window, got "
            f"{len(baseline)}")
        assert {r["window_instance"] for r in baseline} == {"4401", "4402"}, (
            "registration results must carry the window instance "
            f"identity, got {[r.get('window_instance') for r in baseline]}")
        assert all(r["ok"] for r in baseline)
        assert not any(r.get("failure")
                       for r in source.registration_results), (
            "no failure facts on the happy path")
        assert source.healthy is True
    finally:
        source.stop()


def test_unresolvable_window_id_is_a_failure_fact_not_silent_continue():
    """v2-review P1-1: a registration on an unidentifiable window is a
    recorded failure, never a silent continue."""
    # element 12 has no resolvable CGWindowID.
    source = _source(windows=[11, 12], win_ids={11: 4401})
    source.start(startup_timeout=3.0)
    try:
        unresolved = [r for r in _baseline_facts(source)
                       if r.get("failure") == "window_identity_unresolvable"]
        assert len(unresolved) == 1, (
            "an unresolvable window ID must leave exactly one failure fact")
        # No ambiguous ok-True fact without a window identity may exist:
        # "registration succeeded" must not read as "window covered".
        assert not any(r.get("window_instance") is None and r.get("ok")
                       for r in _baseline_facts(source)), (
            "an ok-True fact without a window_instance is the ambiguous "
            "shape this slice exists to forbid")
        # The resolvable window is still facted and tracked.
        resolved = [r for r in _baseline_facts(source)
                    if r["window_instance"] == "4401"]
        assert len(resolved) == 1 and resolved[0]["ok"] is True
        assert any("resolvable CGWindowID" in m
                   for m in source.limitations)
    finally:
        source.stop()


def test_axwindows_enumeration_failure_is_explicit_not_zero_windows():
    """0416 gap-1 (macOS side): rc != 0 is an enumeration FAILURE, not an
    empty window list — it must be a first-class fact, and it must not
    erase the app-level create coverage that still exists."""
    source = _source(copy_rc=-25209)
    source.start(startup_timeout=3.0)
    try:
        enum = [r for r in source.registration_results
                if r.get("scope") == "enumeration"]
        assert len(enum) == 1, "exactly one explicit enumeration fact"
        assert enum[0]["ok"] is False
        assert enum[0]["rc"] == -25209
        assert enum[0]["pid"] == 4242
        # Nothing fabricated for the un-enumerated windows.
        assert _baseline_facts(source) == []
        # App-level create coverage is still registered and healthy:
        # the window-level fact downgrades, it does not erase.
        assert any(r["notification"] == "AXWindowCreated" and r["ok"]
                   for r in source.registration_results)
        assert source.healthy is True
        assert source.enumeration_failures, (
            "the enumeration failure must be readable as a fact, not only "
            "prose")
        assert any("enumeration" in m.lower()
                   for m in source.limitations)
    finally:
        source.stop()


def test_axwindows_exception_is_enumeration_failure_too():
    """A raising AXWindows call is the same explicit-failure shape."""
    source = _source(copy_exc=True)
    source.start(startup_timeout=3.0)
    try:
        enum = [r for r in source.registration_results
                if r.get("scope") == "enumeration"]
        assert len(enum) == 1
        assert enum[0]["ok"] is False
        assert enum[0]["rc"] != 0, (
            "a raised enumeration must not read as success rc=0")
        assert _baseline_facts(source) == []
        assert source.healthy is True
    finally:
        source.stop()


def test_rc_zero_null_out_is_a_failure_not_zero_windows():
    """P1 (v4 re-review): rc==0 but the out-pointer was never filled is NOT
    a 'zero windows' result — it is an explicit enumeration failure.

    Before the fix, `_ax_windows` collapsed `rc != 0 or not arr` into
    `([], rc)`, so a NULL out-pointer with rc==0 read back as `([], 0)` —
    success with zero windows. That conflates 'no valid enumeration result'
    with 'a genuinely empty window list'. Now rc==0 + NULL-out is its own
    first-class failure code (-26003) and must not fabricate baseline facts.
    """
    source = _source(null_out=True)  # copy_rc defaults to 0 -> rc==0, NULL out
    source.start(startup_timeout=3.0)
    try:
        enum = [r for r in source.registration_results
                if r.get("scope") == "enumeration"]
        assert len(enum) == 1, "exactly one explicit enumeration fact"
        assert enum[0]["ok"] is False, (
            "rc==0 + NULL out must be a FAILURE fact, not a success")
        assert enum[0]["rc"] == -26003, (
            "the rc==0 + NULL-out shape must carry the dedicated "
            f"enumeration-fault code -26003, got {enum[0]['rc']}")
        # Not a zero-windows success: no baseline facts fabricated.
        assert _baseline_facts(source) == []
        assert source.enumeration_failures
        assert any("enumeration" in m.lower()
                   for m in source.limitations)
    finally:
        source.stop()


def test_legit_empty_array_is_success_not_failure():
    """The legitimate zero-window case IS success: a valid, length-0 array.

    Distinguishes the P1 (rc==0 + NULL out = failure) from the real 'no
    windows open' case, which must read as rc==0 with a valid empty array.
    """
    source = _source(windows=[])  # valid AXWindows, genuinely length 0
    source.start(startup_timeout=3.0)
    try:
        # No enumeration-failure fact: this is a clean success.
        enum = [r for r in source.registration_results
                if r.get("scope") == "enumeration"]
        assert enum == [], (
            f"a valid empty array must NOT be an enumeration failure: "
            f"{enum}")
        assert source.enumeration_failures == [], (
            "a legitimately-empty window list is not an enumeration fault")
        # No baseline window facts (there are no windows), source is healthy.
        assert _baseline_facts(source) == []
        assert source.healthy is True
    finally:
        source.stop()
