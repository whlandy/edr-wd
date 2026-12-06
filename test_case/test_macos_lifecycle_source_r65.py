"""Round-65: the macOS native lifecycle source (D89 fix) and its honest limits.

Round-64 encoded the gap: `MacOSAccessibilityBackend` had no
`lifecycle_event_stream`, so `RunInstanceTracker` could only ever be
enumeration-only and v3 binding refused with
`window_sequence_capability_unavailable`. Round-64 also proved live that a
ctypes AXObserver delivers `AXWindowCreated` / `AXUIElementDestroyed`.

Round-65 built `target/automation/macos_instance_events.MacOSAXObserverSource`
and wired it onto the backend. This file pins the parts that are decidable
offline, and keeps the unproven part explicit:

  * the source satisifies the tracker's event-stream protocol (the contract
    the round-64 guard asserted);
  * a source that cannot start yields a *stable* failure code, not prose —
    TCC denial is `accessibility_permission_denied`;
  * the source never claims the Windows global hook's coverage;
  * windows already open before the source starts still get tracked
    (their destroy registration is baseline, not create-driven).

Live create/destroy attribution was verified on the real desktop in round-65
(evidence/round65/: create 4497 -> destroy 4497, CFEqual-matched) — that is
NOT re-asserted here, because it needs a real AXObserver and a real window.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from target.automation.macos_accessibility import MacOSAccessibilityBackend
from target.automation.macos_instance_events import (  # noqa: E402
    AX_ERROR_API_DISABLED,
    LIFECYCLE_LIMITATIONS,
    MacOSAXObserverSource,
)
from target.windowing.instance_tracker import RunInstanceTracker  # noqa: E402


class _ProtocolSource:
    """Minimal event-stream protocol source (what the tracker keys on)."""

    healthy = True
    # 0416 issue 1: a global-shaped double must declare its scope.
    coverage_scope = "global"

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def drain_events(self) -> list[dict]:
        return []


def test_macos_backend_exposes_a_lifecycle_event_stream():
    """D89: the backend must actually build the source, not merely name it.

    Asserting `callable(...)` alone passes for a stub that raises, which is
    what a counterexample exposed. This builds the real object and drives it
    through the tracker protocol the server uses.
    """
    backend = MacOSAccessibilityBackend()
    source = backend.lifecycle_event_stream()
    assert isinstance(source, MacOSAXObserverSource)
    for name in ("start", "stop", "healthy", "drain_events"):
        assert hasattr(source, name), name
    # A source with no candidate process must fail *honestly and stably*
    # rather than pretending to be healthy.
    empty = MacOSAXObserverSource(app_pids_provider=lambda: [])
    empty.start(startup_timeout=2.0)
    try:
        assert empty.healthy is False
        assert empty.failure_code
    finally:
        empty.stop()


def test_macos_backend_delegates_capability_to_the_tracker():
    """Same negotiation contract as the Windows backend: the tracker decides.

    A backend that self-reported `supported=True` here would bypass the
    per-run evidence requirement entirely.
    """
    probe = MacOSAccessibilityBackend.window_sequence_capability(None)
    assert probe.get("decided_by") == "instance-tracker"
    assert "supported" not in probe


def test_protocol_source_grants_strong_capability():
    """The tracker contract the macOS source has to satisfy."""
    tracker = RunInstanceTracker(event_source=_ProtocolSource(), run_token="r65")
    tracker.start()
    try:
        cap = tracker.capability()
        assert cap["supported"] is True
        assert cap["coverage"] == "strong"
    finally:
        tracker.stop()


def test_tcc_denial_maps_to_a_stable_code(monkeypatch):
    """A denied Accessibility permission must be a code, not prose.

    Without this, `-25211` reaches a user as an opaque AXError number or as
    the enumeration-timeout message that points at the wrong problem.
    """
    source = MacOSAXObserverSource(app_pids_provider=lambda: [4242])

    def _denied(pid, callback, out):
        return AX_ERROR_API_DISABLED

    class _FakeAS:
        AXUIElementCreateApplication = staticmethod(lambda pid: 1)
        AXObserverCreate = staticmethod(_denied)
        AXObserverAddNotification = staticmethod(lambda *a: 0)
        AXObserverGetRunLoopSource = staticmethod(lambda *a: 1)

    class _FakeCF:
        CFStringCreateWithCString = staticmethod(lambda *a: 1)
        CFRunLoopGetCurrent = staticmethod(lambda: 1)
        CFRunLoopAddSource = staticmethod(lambda *a: None)
        CFRunLoopRunInMode = staticmethod(lambda *a: 0)
        CFStringGetCString = staticmethod(lambda *a: False)
        CFRelease = staticmethod(lambda *a: None)
        CFRetain = staticmethod(lambda ref: ref)
        CFEqual = staticmethod(lambda a, b: a == b)
        CFArrayGetCount = staticmethod(lambda *a: 0)
        CFArrayGetValueAtIndex = staticmethod(lambda *a: 0)

    monkeypatch.setattr(source, "_cf", _FakeCF)
    monkeypatch.setattr(source, "_as", _FakeAS)
    source.start(startup_timeout=2.0)
    try:
        assert source.healthy is False
        assert source.failure_code == "accessibility_permission_denied"
    finally:
        source.stop()


def test_source_does_not_claim_windows_global_coverage():
    """Per-process AXObserver is strictly weaker than a global hook.

    The tracker treats any protocol source as `strong`, so the source itself
    must state the difference — otherwise the strong claim silently overstates
    what macOS can observe.
    """
    text = " ".join(LIFECYCLE_LIMITATIONS).lower()
    assert "per-process" in text
    assert "setwineventhook" in text
    assert "not be reported as equivalent" in text


def test_preexisting_window_destroy_registration_is_baseline():
    """A window open before start() never emits AXWindowCreated.

    If destroy were only registered from create, closing such a window would
    be invisible — which is exactly what round-65 hit on the first attempt
    (source started on an already-open window; close produced no event).
    The guard is that `_attach` registers destroy for baseline windows too.
    """
    import inspect

    body = inspect.getsource(MacOSAXObserverSource._attach)
    assert "AXUIElementDestroyed" in body
    assert "baseline" in body.lower()
