"""
D23 regression — a composite scroll must not report dispatched for a dry-run.

`scroll_and_verify`, `scroll_until_visible`, `page_table`, and
`ScrollCoordinator.step` all used to treat any `ActionReceipt.ok` as "an input
event was dispatched". A dry-run backend returns `ok=True` with
`method="dry_run"` and sends nothing, so those composites reported
`dispatched:true / event_dispatched:true` (and `no_scroll_effect`) for input
that never left the process, while the raw `scroll` tool honestly reported
`event_dispatched:false` for the same gate.

The fix derives `dispatched` from the receipt's payload through
`pointer_result.event_dispatched_for`. These tests pin that boundary: a
dry-run receipt is NOT a dispatch, an ok non-dry-run receipt still is, and a
real dispatch whose content happens to move still succeeds.
"""

from __future__ import annotations

import copy

import pytest

from action_dispatcher.receipts import ActionReceipt
from observations.snapshot import build_snapshot
from scroll.observer import Observer
from scroll.results import (
    Reason,
    ScrollResult,
    Strategy,
    dispatched_from_receipts,
    receipt_event_dispatched,
)
from scroll.scroll_and_verify import scroll_and_verify


_BASE = [
    {"process_name": "X", "pid": 1, "native_window_id": "w",
     "title": "Main", "kind": "window"},
    {"process_name": "X", "pid": 1, "native_window_id": "w",
     "title": "OK", "kind": "control", "control_type": "Button",
     "text": "value"},
]


def _receipt(result):
    return ActionReceipt.from_ok(
        action_id="pointer.scroll", action_code="A029",
        request_id=None, result=result,
    )


def _dry_run_receipt(clicks=-3):
    # Exactly the payload the backend returns when EDR_WD_ALLOW_REAL_CLICKS is
    # unset; normalize() keeps it in `result`.
    return _receipt({"ok": True, "method": "dry_run", "clicks": clicks})


def _real_receipt(clicks=-3):
    return _receipt({"ok": True, "method": "pyautogui.scroll", "clicks": clicks})


def _observer(targets_delta=False):
    state = {"n": 0}

    def targets_fn():
        state["n"] += 1
        if targets_delta and state["n"] >= 2:
            mod = copy.deepcopy(_BASE)
            mod[1]["text"] = "moved"
            return mod
        return copy.deepcopy(_BASE)

    return Observer(targets_fn=targets_fn, backend="x", host="h")


# ── The helper the composites now share ─────────────────────────────────────


def test_dry_run_receipt_is_not_a_dispatch():
    assert receipt_event_dispatched(_dry_run_receipt()) is False
    assert dispatched_from_receipts([_dry_run_receipt()]) is False


def test_real_receipt_is_a_dispatch():
    assert receipt_event_dispatched(_real_receipt()) is True
    assert dispatched_from_receipts([_real_receipt()]) is True


def test_real_dispatch_without_method_key_is_a_dispatch():
    # A real backend may omit `method`; an ok receipt with no dry-run marker
    # must still count as dispatched.
    assert receipt_event_dispatched(
        _receipt({"ok": True, "clicks": -3})
    ) is True


def test_one_real_dispatch_among_dry_runs_counts():
    assert dispatched_from_receipts(
        [_dry_run_receipt(), _real_receipt()]
    ) is True


def test_payload_less_receipt_falls_back_to_ok():
    # No payload to read: ok is the only signal available (legacy shape).
    assert receipt_event_dispatched(_receipt(None)) is True


def test_markerless_payload_falls_back_to_ok():
    # A payload that carries no dispatch marker (e.g. an echoed arg dict) is
    # not evidence either way; ok still decides.
    assert receipt_event_dispatched(_receipt({"clicks": -3})) is True


def test_failed_receipt_is_never_a_dispatch():
    failed = ActionReceipt.from_error(
        code="backend_error", action_id="pointer.scroll",
        action_code="A029", request_id=None, message="boom",
        result={"ok": True, "method": "pyautogui.scroll"},
    )
    assert receipt_event_dispatched(failed) is False


# ── scroll_and_verify ───────────────────────────────────────────────────────


def test_scroll_and_verify_dry_run_is_not_dispatched():
    def dispatch(*, strategy, amount=None, strategy_ref=None):
        return _dry_run_receipt()

    r = scroll_and_verify(
        dispatch=dispatch, observer=_observer(), strategy=Strategy.WHEEL
    )
    assert r.dispatched is False
    assert r.reason is Reason.NOT_DISPATCHED
    assert r.to_dict()["event_dispatched"] is False
    assert r.to_dict()["dispatched"] is False


def test_scroll_and_verify_real_dispatch_still_succeeds():
    def dispatch(*, strategy, amount=None, strategy_ref=None):
        return _real_receipt()

    r = scroll_and_verify(
        dispatch=dispatch, observer=_observer(targets_delta=True),
        strategy=Strategy.WHEEL,
    )
    assert r.dispatched is True
    assert r.moved is True
    assert r.to_dict()["event_dispatched"] is True


# ── scroll_until_visible ────────────────────────────────────────────────────


def _list_snapshot():
    targets = [
        {"process_name": "X", "pid": 1, "native_window_id": "w",
         "title": "Main", "kind": "window"},
        {"process_name": "X", "pid": 1, "native_window_id": "w",
         "title": "item", "kind": "control", "control_type": "Text",
         "text": "row"},
    ]
    return build_snapshot(
        targets=targets, backend="x", host="h",
        captured_at="2026-08-01T00:00:00Z",
    )


class _StaticObserver(Observer):
    """Observer that always returns the same snapshot (no movement)."""

    def __init__(self, snapshot):
        self._snapshot = snapshot
        super().__init__(targets_fn=lambda: [], backend="x", host="h")

    def snapshot(self):
        return self._snapshot


class _FlatDetector:
    """Detects a plain FLAT surface so the controller plans a wheel."""

    def detect(self, snapshot):
        from scroll.detect import DetectionResult, PageStructure

        return DetectionResult(
            structure=PageStructure.FLAT, confidence=0.0
        )


def test_scroll_until_visible_dry_run_is_not_dispatched():
    from scroll.executor import ScrollExecutor
    from scroll.scroll_until_visible import run_scroll_until_visible

    class _Source:
        def make_observer(self):
            return _StaticObserver(_list_snapshot())

    class _Adapter:
        def execute_all(self, plan):
            return [_dry_run_receipt()]

    r = run_scroll_until_visible(
        _Source(),
        target_text_re="__never_present__",
        direction="down",
        max_steps=2,
        executor=ScrollExecutor(_Adapter()),
        detector=_FlatDetector(),
    )
    assert r["dispatched"] is False
    assert r["event_dispatched"] is False
    assert r["reason"] == "not_dispatched"


# ── page_table ──────────────────────────────────────────────────────────────


def test_page_table_dry_run_is_not_dispatched():
    from scroll.detect import DetectedControl, DetectionResult, PageStructure
    from scroll.page_table import step_page_table
    from scroll.executor import ScrollExecutor

    owner = DetectedControl(
        target=_list_snapshot().targets[1], enabled=True
    )
    detection = DetectionResult(
        structure=PageStructure.PAGINATED,
        next_controls=(owner,),
        prev_controls=(),
        confidence=1.0,
    )

    class _Adapter:
        def execute_all(self, plan):
            return [_dry_run_receipt()]

    r = step_page_table(
        detection,
        "next",
        before=_list_snapshot(),
        observer=_StaticObserver(_list_snapshot()),
        executor=ScrollExecutor(_Adapter()),
        verify=False,
    )
    assert r.dispatched is False
    assert r.reason is Reason.NOT_DISPATCHED


# ── scroll_with_policy (single-attempt strategy executor) ───────────────────


def test_scroll_with_policy_dry_run_is_not_dispatched():
    from scroll.policy import ScrollPolicy, scroll_with_policy

    def dispatch(*, strategy, amount=None, strategy_ref=None):
        return _dry_run_receipt()

    r = scroll_with_policy(
        dispatch=dispatch,
        verify=lambda: True,
        policy=ScrollPolicy(),
        strategy=Strategy.WHEEL,
    )
    assert r.dispatched is False
    assert r.reason is Reason.NOT_DISPATCHED


# ── ScrollResult envelope stays self-consistent ─────────────────────────────


def test_not_dispatched_envelope_never_claims_dispatch():
    d = ScrollResult.not_dispatched().to_dict()
    assert d["dispatched"] is False
    assert d["event_dispatched"] is False
    assert d["code"] == "not_dispatched"
