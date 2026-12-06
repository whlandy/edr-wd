"""Guard for round-64 D89 root cause: macOS has no native lifecycle event
source, so v3 (window-sequence) replay is structurally unreachable.

D89 as logged in runs/20261206-1306.md: a ready macOS trajectory replay stops at
`{"outcome":"blocked","reason":"bind refused",
"code":"window_sequence_capability_unavailable"}` with `dispatchInputs:0`.

Round-64 traced why. `RunInstanceTracker.start()`
(target/windowing/instance_tracker.py) is honest about coverage:

  * a source exposing `start/stop/healthy/drain_events` is treated as an event
    stream and grants `coverage="strong"`  -> `capability().supported=True`;
  * a snapshot-only source is `coverage="enumeration-only"` -> `supported=False`
    by design ("DESTROY+CREATE reuse of the same handle cannot be proven").

`WindowBinding` refuses unless it can build a `strong` tracker, and the server
only offers that path when `backend.lifecycle_event_stream()` is callable
(target/server.py). Only the Windows backend implements it — via
`WindowsEventHookSource`, a native `SetWinEventHook` subscription
(target/automation/instance_events.py). macOS has no such class and no
AXObserver code anywhere:

    grep -rn "AXObserver" --include=*.py .   ->  0 hits

The recap at the top of this round's report says "macOS records via polling".
That is true for the *recorder* (`MacOSWindowEventDriver`) but a poller cannot
satisfy the tracker by design, so it does not unblock D89.

Round-64 live evidence (local-mac-macos, no record lease, no clicks): a native
AXObserver is reachable from the deployed python (ctypes -> ApplicationServices)
and does deliver the primary lifecycle facts —

    AXObserverCreate(Calculator 9489)      rc=0, observer non-null
    AXObserverCreate(TextEdit 33243)       rc=0
    AXObserverCreate(EDR client 36362)     rc=0  (attach only, no GUI)
    open TextEdit synthetic doc            -> AXWindowCreated
    AXPress kAXCloseButton on that window  -> AXUIElementDestroyed

(evidence/round64/AX1..AX5_*.json, ax_observer_probe*.py, ax_close_synthetic.py)
No AppKit protocol module is installed, so a source must necessarily be ctypes,
which also gives direct control over the TCC-denied error (-25211).

This guard is intentionally RED: it encodes the missing implementation, not a
decision to keep the gap. Delete it when the macOS source lands.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from target.automation.macos_accessibility import MacOSAccessibilityBackend
from target.automation.windows_pywinauto import WindowsPywinautoBackend
from target.windowing.instance_tracker import RunInstanceTracker

REPO = Path(__file__).resolve().parents[1]


class _StaticSource:
    """A complete LifecycleEventStream-protocol source (start/stop/drain/healthy)."""

    healthy = True
    # 0416 issue 1: scope is an explicit contract now; a global-shaped
    # double must say so.
    coverage_scope = "global"

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def drain_events(self) -> list[dict]:
        return []


def test_protocol_source_grants_strong_capability():
    """Pin the tracker contract the macOS source must satisfy."""
    tracker = RunInstanceTracker(event_source=_StaticSource(), run_token="r64")
    tracker.start()
    try:
        cap = tracker.capability()
        assert cap["supported"] is True
        assert cap["coverage"] == "strong"
    finally:
        tracker.stop()


def test_windows_backend_declares_the_stream_factory():
    """Contrast: the Windows backend is the one that ships the factory."""
    assert callable(getattr(WindowsPywinautoBackend, "lifecycle_event_stream", None))
    assert callable(getattr(WindowsPywinautoBackend,
                            "window_sequence_capability", None))


def test_macos_backend_exposes_a_lifecycle_event_stream():
    """CLOSED in round-65: the macOS backend now ships the factory.

    This was the round-64 RED encoding of D89. Round-65 added
    ``target/automation/macos_instance_events.py`` and wired
    ``MacOSAccessibilityBackend.lifecycle_event_stream`` onto it; the
    behaviour (create/destroy attribution, TCC error code, weaker-than-global
    coverage) is covered by test_case/test_macos_lifecycle_source_r65.py.
    """
    assert callable(getattr(MacOSAccessibilityBackend,
                            "lifecycle_event_stream", None))
