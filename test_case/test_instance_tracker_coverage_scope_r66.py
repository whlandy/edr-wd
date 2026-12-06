"""Round-66: a protocol source's coverage scope, not its shape, decides strong.

Round-65 wired the macOS AXObserver source onto the backend and the tracker
happily granted ``coverage="strong" / supported=True`` — because
``_is_event_stream_source()`` only asks whether ``drain_events`` exists. But
``AXObserverCreate`` is per-process: the pid set is enumerated once at
``start()``, so a process that appears (or lives and dies) between enumeration
passes is invisible. Design 09 §4.2 states the rule directly:

    macOS 需声明等价 AX/原生实例能力;能力不足时拒绝强连续性,不伪装支持。

D90's earlier numbering in the exploration log collided with the AX-timeout
copy issue (#424); this round uses #532 for the tracker overclaim.

Round-69 (0416 issue 1) tightened the default: round-66 still mapped every
scope other than the exact ``process-local`` literal to ``global``, so a
missing or misspelled declaration re-earned strong coverage. Now a source
must declare ``global`` explicitly; absence/typos/unknown values are
``unknown`` and are refused strong continuity. The Windows global hook and
``LifecycleEventStream`` declare ``global``; in-memory doubles must too.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from target.automation.macos_instance_events import (  # noqa: E402
    MacOSAXObserverSource,
)
from target.windowing.instance_tracker import (  # noqa: E402
    COVERAGE_SCOPE_GLOBAL,
    COVERAGE_SCOPE_PROCESS_LOCAL,
    RunInstanceTracker,
)


class _GlobalProtocolSource:
    """A global-hook-shaped double: it must declare its scope now."""

    healthy = True
    stopped = False
    coverage_scope = COVERAGE_SCOPE_GLOBAL

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def drain_events(self) -> list[dict]:
        return []


class _ProcessLocalSource(_GlobalProtocolSource):
    healthy = True
    stopped = False
    coverage_scope = COVERAGE_SCOPE_PROCESS_LOCAL
    limitations = ["per-process subscription only"]


class _UndeclaredSource:
    """No ``coverage_scope`` attribute at all (structurally distinct class)."""

    healthy = True
    stopped = False

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def drain_events(self) -> list[dict]:
        return []


def _track(source):
    tracker = RunInstanceTracker(event_source=source, run_token="r66")
    tracker.start()
    try:
        return tracker.capability()
    finally:
        tracker.stop()


# ---- the guard ------------------------------------------------------------

def test_process_local_source_is_refused_strong_continuity():
    """The whole point: a per-process source must not be called strong."""
    cap = _track(_ProcessLocalSource())
    assert cap["supported"] is False, cap
    assert cap["coverage"] != "strong", cap
    # enumeration-only is the honest middle: an event stream exists, but it
    # cannot prove continuity for windows outside the enumerated pid set.
    assert cap["coverage"] == "enumeration-only", cap


def test_process_local_limitations_are_surfaced_verbatim():
    """The source's own caveats must reach the capability, not be swallowed."""
    tracker = RunInstanceTracker(
        event_source=_ProcessLocalSource(), run_token="r66")
    tracker.start()
    try:
        cap = tracker.capability()
    finally:
        tracker.stop()
    joined = " ".join(cap["limitations"])
    assert "process-local" in joined
    assert "per-process subscription only" in joined


def test_global_source_still_grants_strong():
    """An explicitly global source keeps strong coverage."""
    cap = _track(_GlobalProtocolSource())
    assert cap["supported"] is True, cap
    assert cap["coverage"] == "strong", cap


def test_declared_global_scope_is_honoured():
    class _ExplicitGlobal(_GlobalProtocolSource):
        coverage_scope = COVERAGE_SCOPE_GLOBAL

    cap = _track(_ExplicitGlobal())
    assert cap["supported"] is True
    assert cap["coverage"] == "strong"


# ---- 0416 issue 1: absence and typos must not grant strong -----------------

def test_undeclared_scope_is_refused_strong():
    """No declaration is not a global declaration (0416 issue 1)."""
    cap = _track(_UndeclaredSource())
    assert cap["supported"] is False, cap
    assert cap["coverage"] == "enumeration-only", cap
    joined = " ".join(cap["limitations"]).lower()
    assert "undeclared" in joined or "unrecognized" in joined


def test_misspelled_scope_is_refused_strong():
    """A typo must fail closed, not re-earn strong coverage."""
    class _Typo(_GlobalProtocolSource):
        coverage_scope = "process_local"  # underscore, not the constant

    cap = _track(_Typo())
    assert cap["supported"] is False, cap
    assert cap["coverage"] == "enumeration-only", cap


def test_unknown_scope_value_is_refused_strong():
    class _Unknown(_GlobalProtocolSource):
        coverage_scope = "desktop-wide"

    cap = _track(_Unknown())
    assert cap["supported"] is False, cap
    assert cap["coverage"] == "enumeration-only", cap


# ---- the production source carries the declaration ------------------------

def test_macos_ax_observer_source_declares_process_local():
    """The source that motivated the fix must say what it is.

    If this assertion ever passes vacuously or the attribute is dropped, the
    tracker silently reverts to claiming strong coverage for macOS.
    """
    assert MacOSAXObserverSource.coverage_scope == COVERAGE_SCOPE_PROCESS_LOCAL
    # And the tracker, given that real class (not one process), refuses it.
    source = MacOSAXObserverSource(app_pids_provider=lambda: [])
    source.start(startup_timeout=2.0)
    try:
        assert source.healthy is False  # no processes -> honest failure
    finally:
        source.stop()
    cap = _track(MacOSAXObserverSource(app_pids_provider=lambda: []))
    assert cap["supported"] is False, cap


def test_windows_hook_source_declares_global():
    """The global hook must keep its explicit global declaration."""
    from target.automation.instance_events import WindowsEventHookSource

    assert WindowsEventHookSource.coverage_scope == COVERAGE_SCOPE_GLOBAL
