"""Guard for round-50 action-receipt loss (D93, offline, repo code).

Live reproduction on `local-mac-ws8767` (real clicks) against a self-built
probe whose main thread busy-waits (window paints via WindowServer, but the
app services no events):

  R50E launched         23:49:12 UTC (hang 60s)
  click_at(876,718)     23:49:53 -> 23:50:06  =>  ok:true/event_dispatched:true
  app resumed           23:50:11
  press log              "press 1 at 2026-12-05T23:50:10Z"   (24s late)
  control (same click after resume) => press ~immediately

So a coordinate click returned success while the app could not receive it;
the click applied only when the app resumed. `click_target` correctly failed
closed (`window_control_scope_unavailable`) on the same hung window, so the
honesty gap is specific to the raw pointer primitives.

The P0.3 invariant in target/scroll/pointer_result.py says raw ``ok=true`` is
NEVER sufficient to claim success, and `verification_unavailable` is the
canonical code for "dispatched but effect could not be confirmed". D93: the
macOS coordinate-click path emits `code:"ok"` with no post-dispatch
verification, so a caller cannot tell "landed now" from "landed 24s later" or
"never landed".

FIX (code-driven): the real-dispatch paths in `click_at` now attach the D93
verification layer via `MacOSAccessibilityBackend._pointer_receipt` — the
blind `code:"ok"` success envelope is gone.  A dispatched-but-unverified click
normalizes to `code:"verification_unavailable"` (stable P0.3 code) with
`verification:"unverified"`, and a responsive frontmost click is distinguishable
via `verification:"frontmost_observed"` + `observed`.  The live E4c/E4d receipts
below are the HISTORICAL defect record; the living contract against current
code is `test_case/test_macos_click_at_verification_r57.py` (same
anti-frozen-JSON lesson as r69→r72 for D116).  No automatic retry of an
unknown-effect click is implied or performed anywhere in this path.

Evidence: recordings/exploration/evidence/round50/
  E4c_click_hung.json, E4d_click_responsive.json, /tmp/r50_press.log
"""
from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "recordings" / "exploration" / "evidence" / "round50"


def _ev(name: str) -> dict:
    return json.loads((EVIDENCE / name).read_text())


def test_hung_target_frozen_receipt_recorded_plain_ok_historical():
    """HISTORICAL defect record (pre-fix): a hung-target click froze as
    `code:"ok"` with NO verification field — the defect.

    Frozen evidence can never flip, so this test does NOT guard the fix; it
    pins the shape the buggy code produced.  The LIVE contract (dispatch
    success must not read as effect success; no auto-retry) is code-driven in
    `test_macos_click_at_verification_r57.py`.  Same anti-frozen-JSON lesson
    as r69→r72 for D116: relabel the historical red, point at the code guard.
    """
    hung = _ev("E4c_click_hung.json")
    assert hung["ok"] is True, "defect record: the OS event WAS dispatched"
    assert hung["event_dispatched"] is True
    # The frozen pre-fix shape: reported as plain success, no verification
    # layer at all. (Current code adds verification:unverified + a stable
    # code on the unverified path — see r57.)
    assert hung.get("code") == "ok", (
        "frozen E4c no longer reads as plain ok; the defect record changed")
    assert "verification" not in hung, (
        "frozen E4c gained a verification field; the defect record changed")


def test_hung_and_responsive_frozen_receipts_indistinguishable_historical():
    """HISTORICAL defect record (pre-fix): 'landed now' and 'landed 24s later'
    froze to BYTE-IDENTICAL success envelopes — the bug.

    Does not guard the fix (frozen bytes can't flip); it pins the historical
    indistinguishability.  The live distinguishability contract (a
    responsive frontmost click vs an off-target one) is code-driven in
    `test_macos_click_at_verification_r57.py`.
    """
    hung = _ev("E4c_click_hung.json")
    responsive = _ev("E4d_click_responsive.json")
    # Both effects differed (immediate vs 24s-late), yet the frozen receipts
    # carried the same plain-ok envelope and neither had a verification field.
    assert hung.get("code") == responsive.get("code") == "ok"
    assert "verification" not in hung and "verification" not in responsive, (
        "frozen E4c/E4d gained a verification field; the defect record changed")
    # Therefore, in the frozen record, they were indistinguishable — the bug.
    indistinguishable = (
        hung.get("code") == responsive.get("code")
        and "verification" not in hung
        and "verification" not in responsive
    )
    assert indistinguishable, (
        "the frozen defect record no longer shows byte-identical success "
        "envelopes for an immediate and a 24s-late click")


def test_click_target_fails_closed_on_hung_target():
    """Positive control: the AX path already refuses honestly (no regression)."""
    from target.scroll.pointer_result import CODE_NOT_DISPATCHED

    ev = _ev("E2l_click_hung.json")
    assert ev["ok"] is False
    assert ev.get("code") == "window_control_scope_unavailable"
    assert ev.get("event_dispatched") is None or ev.get("event_dispatched") is False
    # It is not a dispatch claim, so it must not look like one.
    assert ev.get("code") != CODE_NOT_DISPATCHED or ev.get("event_dispatched") is False
