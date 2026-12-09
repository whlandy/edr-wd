"""Offline counterexample guard for the (A)-bar dispatch-time revalidation
primitive (v4.6 §7 plan item 1; seventh-review D2/D5/D6).

Scope, exactly as the reviewer scoped it (2026-12-08): this round delivers the
PRIMITIVE plus its OFFLINE counterexamples, and does NOT wire it into the
public grant path. This guard is offline-rerunnable (fake CF/AS + scripted
start-time) — it does NOT run a live AXObserver, does NOT grant strong_scoped,
and does NOT touch the binding gate. Live positive evidence is archived
separately (m1m2_verify.py, Appendix I).

The primitive is ``revalidate_retained`` (on ``MacOSAXObserverSource``); it
proves identity at the dispatch instant only and must refuse on ANY fault.
These tests pin its decision table — in particular the reviewer's
requirement that process identity is read BEFORE and AFTER the window query
and both must agree, and that enumeration/CFEqual faults and a backend that
cannot load all refuse (never pass by default).

``process_start_time_us`` (the D2 microsecond reader, ``proc_pidinfo``
PROC_PIDTBSDINFO pbi_start_tvsec + pbi_start_tvusec) is guarded for its
failure handling: ret < 0, a truncated ret (< struct size), and a raising call
all must yield None (never 0, never a partial value).
"""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from target.automation.macos_instance_events import (  # noqa: E402
    _PROC_PID_TBSDINFO,
    _ProcBsdInfo,
    MacOSAXObserverSource,
)

_FULL_SIZE = ctypes.sizeof(_ProcBsdInfo)


def _new_source():
    return MacOSAXObserverSource(app_pids_provider=lambda: [1])


class _FakeAS:
    """Only needs AXUIElementCreateApplication (the window enum is overridden
    on the instance), mirroring the r73/r69 fake-AS pattern minimally."""

    def __init__(self):
        self.AXUIElementCreateApplication = staticmethod(lambda pid: 1)


class _FakeCF:
    def __init__(self, eq):
        self._eq = eq

    def CFEqual(self, a, b):
        return self._eq(a, b)


# ---- 第九轮 P2-4: CF 所有权反例用的记账替身 ----------------------------
class _LabeledRef:
    """A CF reference that carries a stable label so the tests can assert
    exactly which owned objects were CFReleased."""

    def __init__(self, label):
        self.label = label


class _OwnedArray:
    """Stands in for the owned CFArray that ``_ax_windows`` returns on
    success (rc==0). It is NOT a Python list, so ``_cf_array_items`` must
    materialize it and ``_release_window_array`` must CFRelease it."""

    def __init__(self, items):
        self.label = "arr"
        self.items = items

    @property
    def count(self):
        return len(self.items)


class _OwnCF:
    """CF stand-in that records every release (by label) and every borrow
    access, in call order, so the ownership contract is checkable: the app
    element and the array each released exactly once, the array released
    only AFTER its borrowed elements were consumed, and the binder-owned
    ``retained``/borrowed elements never released directly."""

    def __init__(self, log, eq):
        self._log = log
        self._eq = eq
        self.released = []

    def CFEqual(self, a, b):
        self._log.append("cf_equal")
        return self._eq(a, b)

    def CFRelease(self, ref):
        label = getattr(ref, "label", ref)
        self.released.append(label)
        self._log.append(f"release:{label}")

    def CFArrayGetCount(self, arr):
        return len(arr.items)

    def CFArrayGetValueAtIndex(self, arr, i):
        return arr.items[i]


class _OwnAS:
    def __init__(self, log):
        self._log = log
        self._app = _LabeledRef("app")

    def AXUIElementCreateApplication(self, pid):
        self._log.append("create_app")
        return self._app


# ---- 第十轮 P2: _ax_windows 内部所有权(真实路径,不覆盖替身) ----------
# The 9th-review ownership tests override ``src._ax_windows``; these drive the
# REAL implementation so its own CF handling is what is under test:
#   - the attribute CFString ("AXWindows") is an OWNED ref from
#     CFStringCreateWithCString and must be released on EVERY exit path;
#   - the owned array returned on rc==0 must be released BEFORE returning
#     the -26002 read-failure code (a raising CFArrayGetCount used to leak
#     the array: released() was empty after ( [], -26002 )).


def _scripted_gen(values):
    """A process_start_time_us that yields ``values`` in call order, then
    holds the last (so a pre+post pair is [values[0], values[1]])."""
    state = {"i": 0}

    def gen(pid):
        v = values[min(state["i"], len(values) - 1)]
        state["i"] += 1
        return v

    return gen


def _driven(*, windows, win_ids, enum_rc=0, cf_equal=None, cf_raise=False,
            backend_unavailable=False, gen=None):
    """Wire a source so revalidate_retained's helper calls are fully
    scripted; returns (source, retained_token)."""
    src = _new_source()
    src._as = _FakeAS()

    def _windows(app):
        return list(windows), enum_rc

    src._ax_windows = _windows
    src._window_id = (lambda el: win_ids.get(el))
    retained = ("retained-el",)
    if cf_raise:
        def _eq(a, b):
            raise RuntimeError("CFEqual blew up")
    elif cf_equal is not None:
        _eq = (lambda a, b: cf_equal)
    else:
        _eq = (lambda a, b: a == b)
    if backend_unavailable:
        # Frameworks cannot load => _libs() reports (None, None). Forcing
        # self._cf alone would make _libs() re-load the real framework
        # (available on macOS), so override _libs directly.
        src._libs = lambda: (None, None)
    else:
        src._cf = _FakeCF(_eq)
    if gen is not None:
        src.process_start_time_us = gen
    return src, retained


def test_revalidate_positive_control():
    # everything matches -> alive, no reason (the non-refusing case)
    src, retained = _driven(windows=[("w",)], win_ids={("w",): 77},
                            cf_equal=True, gen=_scripted_gen([100, 100]))
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert alive is True and reason == "", (alive, reason)


def test_revalidate_refuses_generation_mismatch_before_query():
    # start-time differs from the bound value BEFORE the window query ->
    # refuse, and the window query must not even have run.
    queried = {"hit": False}

    def _windows(app):
        queried["hit"] = True
        return [("w",)], 0

    src, retained = _driven(windows=[("w",)], win_ids={("w",): 77},
                            cf_equal=True, gen=_scripted_gen([200, 200]))
    src._ax_windows = _windows
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)   # bound 100, process says 200
    assert (alive, reason) == (False, "pid_generation_mismatch")
    assert queried["hit"] is False, "pre-query generation mismatch must not reach the window query"


def test_revalidate_refuses_generation_mismatch_after_query():
    # pre == bound, but the start-time READ AGAIN after the query differs ->
    # the reviewer's "read before AND after and require both agree" check.
    src, retained = _driven(windows=[("w",)], win_ids={("w",): 77},
                            cf_equal=True, gen=_scripted_gen([100, 300]))
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert (alive, reason) == (False, "pid_generation_mismatch")


# ---- 第九轮 P1-1: 缺失身份不参与相等判定 --------------------------
# The 8th-review primitive passed ``None == None``: when the bound start-time
# was never captured AND both reads failed, every equality check was
# ``None == None`` and revalidate wrongly returned alive. A missing identity
# must refuse — it must not participate in an equality judgement at all.


def test_revalidate_refuses_bound_generation_missing():
    # expected_start_time_us is None (bound generation never captured):
    # refuse with pid_generation_unavailable, and do NOT even read the
    # process start-time (a missing identity never reaches a comparison).
    reads = {"n": 0}

    def gen(pid):
        reads["n"] += 1
        return 100

    src, retained = _driven(windows=[("w",)], win_ids={("w",): 77},
                            cf_equal=True, gen=gen)
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=None)
    assert (alive, reason) == (False, "pid_generation_unavailable")
    assert reads["n"] == 0, (
        "a missing bound generation must refuse before any start-time read, "
        f"not compare None==None; reads={reads['n']}")


def test_revalidate_refuses_failed_pre_read():
    # the bound generation is valid (100) but the PRE query fails (None) ->
    # a read failure is a fault, never "the generation is unchanged".
    src, retained = _driven(windows=[("w",)], win_ids={("w",): 77},
                            cf_equal=True, gen=_scripted_gen([None, 100]))
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert (alive, reason) == (False, "pid_generation_read_failed")


def test_revalidate_refuses_failed_post_read():
    # pre == bound (100), the window matches, but the POST read fails (None)
    # -> the "read before AND after, both must succeed" requirement.
    src, retained = _driven(windows=[("w",)], win_ids={("w",): 77},
                            cf_equal=True, gen=_scripted_gen([100, None]))
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert (alive, reason) == (False, "pid_generation_read_failed")


def test_revalidate_refuses_window_not_found():
    # enumeration succeeds but no window has the bound CGWindowID.
    src, retained = _driven(windows=[("other",)], win_ids={("other",): 99},
                            cf_equal=True, gen=_scripted_gen([100, 100]))
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert (alive, reason) == (False, "window_not_found")


def test_revalidate_refuses_enumeration_failure():
    # a nonzero enum rc is a fault, not "zero windows" (v4 slice-1 rule).
    src, retained = _driven(windows=[("w",)], win_ids={("w",): 77},
                            enum_rc=-26001, cf_equal=True,
                            gen=_scripted_gen([100, 100]))
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert (alive, reason) == (False, "window_enumeration_failed")


def test_revalidate_refuses_cf_equal_mismatch():
    # the right CGWindowID is present, but its current element is NOT
    # CFEqual to the retained one (same-name sibling / rebuilt window).
    src, retained = _driven(windows=[("w",)], win_ids={("w",): 77},
                            cf_equal=False, gen=_scripted_gen([100, 100]))
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert (alive, reason) == (False, "cf_equal_mismatch")


def test_revalidate_refuses_cf_equal_exception():
    src, retained = _driven(windows=[("w",)], win_ids={("w",): 77},
                            cf_raise=True, gen=_scripted_gen([100, 100]))
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert (alive, reason) == (False, "cf_equal_failed")


def test_revalidate_refuses_backend_unavailable():
    # CoreFoundation/ApplicationServices cannot load -> refuse, not pass.
    src, retained = _driven(windows=[("w",)], win_ids={("w",): 77},
                            backend_unavailable=True,
                            gen=_scripted_gen([100, 100]))
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert (alive, reason) == (False, "backend_unavailable")


# ---- process_start_time_us (the D2 microsecond reader) failure handling ----


def _fake_proc_func(ret, sec=0, usec=0, raise_exc=False):
    def fake(pid, flavor, _unused, byref, size):
        assert flavor == _PROC_PID_TBSDINFO
        if raise_exc:
            raise RuntimeError("proc_pidinfo exploded")
        s = ctypes.cast(byref, ctypes.POINTER(_ProcBsdInfo))[0]
        s.pbi_start_tvsec = sec
        s.pbi_start_tvusec = usec
        return ret

    return fake


def test_start_time_us_returns_combined_microseconds():
    src = _new_source()
    src._proc_pidinfo = lambda: _fake_proc_func(_FULL_SIZE, sec=111,
                                                usec=222333)
    assert src.process_start_time_us(5) == 111 * 1_000_000 + 222333


def test_start_time_us_refuses_truncated_return():
    # ret < sizeof(struct) => the buffer was truncated => microseconds
    # untrustworthy => None (never a partial value).
    src = _new_source()
    src._proc_pidinfo = lambda: _fake_proc_func(100, sec=1, usec=1)
    assert src.process_start_time_us(5) is None


def test_start_time_us_refuses_error_return():
    src = _new_source()
    src._proc_pidinfo = lambda: _fake_proc_func(-1)
    assert src.process_start_time_us(5) is None


def test_start_time_us_refuses_zero_return():
    src = _new_source()
    src._proc_pidinfo = lambda: _fake_proc_func(0)
    assert src.process_start_time_us(5) is None


def test_start_time_us_refuses_raising_call():
    src = _new_source()
    src._proc_pidinfo = lambda: _fake_proc_func(_FULL_SIZE, raise_exc=True)
    assert src.process_start_time_us(5) is None


def test_start_time_us_refuses_missing_symbol():
    # proc_pidinfo not resolvable (non-macOS / stripped lib) => None, not 0.
    src = _new_source()
    src._proc_pidinfo = lambda: None
    assert src.process_start_time_us(5) is None


# ---- 第九轮 P2-4: CF 所有权(新身份重验路径) --------------------------
# The revalidation path creates TWO owned references per call: the
# AXUIElementCreateApplication element and the window array from
# _ax_windows. Neither may leak, and the array may only be released AFTER
# its borrowed window elements have been consumed (window-id read + CFEqual),
# while the binder-owned ``retained`` element must never be released here.


def _owned_source(*, enum_rc=0, match_window=True):
    """Wire a source whose CF/AS fakes record every release and borrow
    access in call order; returns (source, retained, own_cf, order_log)."""
    log: list[str] = []
    src = _new_source()
    own_cf = _OwnCF(log, eq=lambda a, b: a is not None)
    src._cf = own_cf
    src._as = _OwnAS(log)
    w = _LabeledRef("win-77")
    arr = _OwnedArray([w] if match_window else [_LabeledRef("win-other")])
    src._ax_windows = lambda app: (arr, enum_rc)
    src._window_id = lambda el: (77 if el is w else 99)
    src.process_start_time_us = lambda pid: 100
    retained = _LabeledRef("retained")
    return src, retained, own_cf, log


def test_cf_ownership_app_and_array_each_released_once():
    src, retained, own_cf, log = _owned_source()
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert (alive, reason) == (True, ""), (alive, reason)
    # Exactly the two owned objects released, each once — no leak, no
    # double-release. The binder-owned ``retained`` and the borrowed window
    # element must NOT be released here.
    assert sorted(own_cf.released) == ["app", "arr"], own_cf.released
    assert "retained" not in own_cf.released
    assert "win-77" not in own_cf.released


def test_cf_ownership_array_released_after_borrow_consumed():
    # The array's borrowed element must be read (window-id) AND CFEqual'd
    # before the array is released — releasing the array first would leave a
    # dangling borrow. The release order log makes that explicit.
    src, retained, own_cf, log = _owned_source()
    src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    i_cf_equal = log.index("cf_equal")
    i_release_arr = log.index("release:arr")
    assert i_release_arr > i_cf_equal, (
        "the window array was released before its borrowed element was "
        f"consumed by CFEqual; order={log}")


def test_cf_ownership_app_released_on_enumeration_failure():
    # Even when the window enum fails (a refused result), the app element
    # must still be released (finally), and there is no array to release.
    src, retained, own_cf, log = _owned_source(enum_rc=-26001)
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert (alive, reason) == (False, "window_enumeration_failed")
    assert sorted(own_cf.released) == ["app"], own_cf.released


def test_cf_ownership_app_released_on_cf_equal_exception():
    # A raising CFEqual must still release both owned objects (app + array)
    # on the way out — no leak through the fault path either.
    src, retained, own_cf, log = _owned_source()

    def boom(a, b):
        raise RuntimeError("CFEqual blew up")

    own_cf.CFEqual = boom
    alive, reason = src.revalidate_retained(
        retained, expected_pid=5, expected_window_id=77,
        expected_start_time_us=100)
    assert (alive, reason) == (False, "cf_equal_failed")
    assert sorted(own_cf.released) == ["app", "arr"], own_cf.released


class _AxCF:
    """CF stand-in for the REAL ``_ax_windows`` path: hands out labeled
    refs for CFStringCreateWithCString, records every CFRelease by label
    in call order, and can raise from CFArrayGetCount (the -26002 shape).
    The owned array is labeled lazily at CFArrayGetCount time (both that
    call and the later CFRelease see the SAME _CFRef object, so id()
    keys match)."""

    def __init__(self, count_raises=False):
        self.count_raises = count_raises
        self.released = []
        self._next = 0
        self._arr_label = {}  # id(_CFRef instance) -> "arr-N"

    def _label(self, prefix):
        self._next += 1
        return f"{prefix}-{self._next}"

    def CFStringCreateWithCString(self, alloc, s, enc):
        return _LabeledRef(self._label("str"))

    def CFRelease(self, ref):
        label = (getattr(ref, "label", None)
                 or self._arr_label.get(id(ref)) or repr(ref))
        self.released.append(label)

    def CFArrayGetCount(self, arr):
        self._arr_label.setdefault(id(arr), self._label("arr"))
        if self.count_raises:
            raise RuntimeError("CFArrayGetCount blew up")
        return 0

    def CFArrayGetValueAtIndex(self, arr, i):
        raise AssertionError("not expected in these scenarios")


class _AxAS:
    """AS stand-in for the REAL ``_ax_windows`` path: CopyAttributeValue
    fills the out CFRef (the real _CFRef behind ctypes.byref) with a
    non-NULL marker and returns rc; null_out leaves it NULL (the -26003
    shape)."""

    def __init__(self, rc=0, cf=None, null_out=False):
        self.rc = rc
        self.cf = cf
        self.null_out = null_out
        self.seen = []

    def AXUIElementCopyAttributeValue(self, app, attribute, out):
        self.seen.append(getattr(attribute, "label", attribute))
        if self.rc == 0 and not self.null_out:
            target = getattr(out, "_obj", None)
            if target is None:  # byref without _obj: fall back to a cast
                target = ctypes.cast(out, ctypes.POINTER(_CFRef))[0]
            target.value = 0xDEAD
        return self.rc


def _drive_ax_windows(*, rc=0, count_raises=False, null_out=False):
    """Wire a source whose REAL _ax_windows runs against _AxCF/_AxAS."""
    src = _new_source()
    cf = _AxCF(count_raises=count_raises)
    as_ = _AxAS(rc=rc, cf=cf, null_out=null_out)
    src._cf = cf
    src._as = as_
    app = _LabeledRef("app")
    windows, enum_rc = src._ax_windows(app)
    return src, cf, as_, windows, enum_rc


def test_ax_windows_releases_attribute_string_on_success():
    # 成功路径:属性字符串必须释放恰一次(owned,不释放 = 每次枚举漏一个
    # CFString)。返回的 owned 数组由调用方释放(这里不判)。
    _, cf, as_, _w, rc = _drive_ax_windows(rc=0)
    assert rc == 0
    assert as_.seen and as_.seen[0].startswith("str-")
    assert cf.released.count(as_.seen[0]) == 1, cf.released


def test_ax_windows_releases_attribute_string_on_nonzero_rc():
    # rc!=0(TCC 拒绝等)同样必须释放属性字符串。
    _, cf, as_, _w, rc = _drive_ax_windows(rc=-25204)
    assert rc == -25204
    assert as_.seen and as_.seen[0].startswith("str-")
    assert cf.released.count(as_.seen[0]) == 1, cf.released


def test_ax_windows_releases_owned_array_on_read_failure_26002():
    # 第十轮 P2 反例:rc==0 拿到 owned 数组后 CFArrayGetCount 抛错 → 必须
    # 在返回 ( [], -26002 ) 前释放该数组;替身复现"释放记录为空"即为红。
    _, cf, as_, windows, rc = _drive_ax_windows(rc=0, count_raises=True)
    assert (windows, rc) == ([], -26002)
    arr_label = [l for l in cf.released if l.startswith("arr-")]
    assert len(arr_label) == 1, (
        "the owned array leaked on the -26002 path; released="
        f"{cf.released}")
    # 属性字符串也必须已释放(同一次调用的两个 owned 引用都不得遗漏)。
    assert any(l.startswith("str-") for l in cf.released), cf.released


def test_ax_windows_releases_attribute_string_on_null_out_26003():
    # rc==0 但 out 为空指针(-26003):字符串必须仍释放,且没有数组可漏。
    _, cf, as_, windows, rc = _drive_ax_windows(null_out=True)
    assert (windows, rc) == ([], -26003)
    assert as_.seen and as_.seen[0].startswith("str-")
    assert cf.released.count(as_.seen[0]) == 1, cf.released
    assert not any(l.startswith("arr-") for l in cf.released), cf.released
