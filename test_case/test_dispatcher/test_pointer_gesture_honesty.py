"""Pointer-gesture receipts must not report a simulated action as executed.

Reproduced live on macOS (2026-12-05, round 33) against a locked EDR window
and, independently, a locked Obsidian window:

* ``execute_action{action_id:"pointer.right_click"}`` with no ``run_token``
  returned ``ok:true / code:"ok"`` while the backend payload was
  ``{"ok": true, "method": "dry_run", ...}`` — nothing was dispatched.

Two independent defects combined to produce the false success:

1. ``execute_action`` calls the backend method directly, so the MCP wrapper's
   ``_ptr_normalize`` envelope (``event_dispatched`` + stable ``code``) never
   runs on the dispatcher path.
2. ``dispatch()`` defaulted ``has_window_lock=True`` and only refused a dry-run
   payload when ``run_token`` was set, so a lock-requiring ``guarded_pointer``
   action succeeded with no lock held and a dry-run payload read as success.

These four tests were the **known un-fixed defects** the 9th review
reclassified from "intended red" to real delivery risks. They are now FIXED
and this file is the green regression guard:

* P1-3 — ``dispatch()`` now defaults ``has_window_lock=False`` (no lock proof);
  lock-requiring actions fail closed at ``check_requires``.
* P1-2 — the dry-run refusal no longer depends on ``run_token``; a
  ``method:"dry_run"`` ``gui_mutation`` payload always yields the stable
  ``gui_action_dry_run`` not-executed receipt, from any call source.

A separate locked-path test (``test_dry_run_refused_even_with_real_lock``)
isolates P1-2: it holds a verified lock so ``check_requires`` passes and the
only remaining gate that can refuse the dry-run payload is the source-
independent step-11 check.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_TARGET = _REPO / "scripts/target"

if str(_TARGET) not in sys.path:
    sys.path.insert(0, str(_TARGET))


import action_dispatcher as ad  # noqa: E402
from action_dispatcher.receipts import CODE_GUI_ACTION_DRY_RUN  # noqa: E402


class _DryRunPointerBackend:
    """Mimics a macOS backend whose real-input gate is closed."""

    def __init__(self):
        self.calls = []

    def right_click_at(self, x, y, expected_process_name=None):
        self.calls.append(("right_click_at", x, y))
        return {
            "ok": True,
            "method": "dry_run",
            "x": x,
            "y": y,
            "note": "right_click_at is in dry-run mode.",
        }

    def drag(self, x1, y1, x2, y2, duration=0.25):
        self.calls.append(("drag", x1, y1, x2, y2))
        return {
            "ok": True,
            "method": "dry_run",
            "start": {"x": x1, "y": y1},
            "end": {"x": x2, "y": y2},
            "duration": duration,
            "note": "drag is in dry-run mode.",
        }

    def get_window_lock(self):
        return {"ok": True, "locked": False, "lock": None}


@pytest.fixture(autouse=True)
def _reset_state():
    ad.cache_clear()
    ad.reset_server_instance_id_for_tests()
    yield
    ad.cache_clear()


@pytest.mark.parametrize(
    "action_id,args",
    [
        ("pointer.right_click", {"x": 10, "y": 10}),
        ("pointer.drag", {"x1": 10, "y1": 10, "x2": 40, "y2": 40}),
    ],
)
def test_legacy_dispatch_reports_dry_run_as_ok(action_id, args):
    """Regression guard for the dry-run false success (now fixed, now green).

    A dry-run payload means the OS never received the gesture. A receipt that
    says ``ok`` and ``code == "ok"`` for it is a false success. With no lock
    held these lock-requiring gestures are refused by ``check_requires``
    (P1-3) before any backend call, and even where a lock were held the
    source-independent dry-run gate (P1-2) would refuse. Either way the
    receipt must not be an executed-action ``ok``.
    """
    backend = _DryRunPointerBackend()
    ad.set_backend_resolver(lambda: backend)

    receipt = ad.dispatch(action_id, args=args, request_id="dry-run-guard")

    assert receipt.code != ad.CODE_OK, (
        "a dry-run pointer payload was reported as an executed action; "
        f"code={receipt.code!r} result={receipt.result!r}"
    )
    assert receipt.result is None or receipt.result.get("method") != "dry_run", (
        "dry-run backend payload surfaced inside a successful receipt"
    )


def test_legacy_dispatch_requires_a_real_lock_for_pointer_gestures():
    """``pointer.right_click`` declares ``requires=("window_lock",)``.

    ``dispatch()`` now defaults ``has_window_lock=False`` (P1-3): a caller with
    no verified lock is NOT presumed to hold one. With no lock passed, the
    guarded pointer action must fail closed at ``check_requires`` instead of
    running a coordinate gesture.
    """
    backend = _DryRunPointerBackend()
    ad.set_backend_resolver(lambda: backend)

    receipt = ad.dispatch("pointer.right_click", args={"x": 10, "y": 10})

    assert receipt.code == ad.CODE_PRECONDITION_FAILED or "window_lock" in (
        receipt.missing or []
    ), (
        "pointer.right_click ran without a verified window lock; "
        f"code={receipt.code!r} missing={receipt.missing!r}"
    )
    # The backend must NOT have been invoked: refusal is before any OS input.
    assert backend.calls == [], (
        "the backend was invoked for a lock-refused gesture; "
        f"calls={backend.calls!r}"
    )


def test_dry_run_refused_even_with_real_lock():
    """Isolate P1-2: with a verified lock held, the dry-run payload is still
    refused — the refusal must not depend on ``run_token`` or on the lock.

    Holding ``has_window_lock=True`` lets ``check_requires`` pass, so the ONLY
    gate that can refuse the ``method:"dry_run"`` ``gui_mutation`` payload is
    the source-independent step-11 check (no ``run_token`` supplied). That is
    what proves the dry-run honesty is call-source-independent, not merely a
    side-effect of the lock failing.
    """
    backend = _DryRunPointerBackend()
    ad.set_backend_resolver(lambda: backend)

    receipt = ad.dispatch(
        "pointer.right_click", args={"x": 10, "y": 10},
        has_window_lock=True, request_id="p12-dry-run-locked",
    )

    assert receipt.code == CODE_GUI_ACTION_DRY_RUN, (
        "with a real lock the dry-run payload must yield the stable "
        f"not-executed receipt, got code={receipt.code!r}"
    )
    assert not receipt.ok, "a dry-run receipt must not be an ok receipt"
    assert receipt.result is None or receipt.result.get("method") != "dry_run", (
        "dry-run backend payload surfaced inside the receipt"
    )
    # The backend WAS invoked (lock held, so the gesture ran into dry-run);
    # that is expected — the point is the receipt reports it as not-executed.


# --- Round 37 (2026-12-06) ------------------------------------------------
# Live macOS reproduction with a semantic click (not only pointer gestures):
# `execute_action{action_id:"gui.click", target_ref:{selector_hint:{text:"Dup
# Action"}}}` returned `ok:true / code:"ok"` while `get_window_lock` reported
# `locked:false`, and the backend payload was `method:"dry_run"`. `gui.click`
# declares `requires=("connected_window","window_lock","target_ref")`, so
# both the lock and the dry-run answer are false successes.
#
# Evidence: recordings/exploration/evidence/round37/F3_execute_click_hint_nolock.json


class _SemanticDryRunBackend(_DryRunPointerBackend):
    """macOS-shaped backend whose semantic click is dry-run and unlocked."""

    def click(self, *args, **kwargs):
        self.calls.append(("click", args, kwargs))
        return {
            "ok": True,
            "method": "dry_run",
            "x": 806,
            "y": 688,
            "note": "click_at is in dry-run mode.",
            "matched_control": {
                "control_id": 2,
                "path": "w1.1",
                "title": "Dup Action",
                "is_enabled": True,
                "rectangle": {"x": 715, "y": 671, "w": 182, "h": 34},
            },
        }


def test_legacy_dispatch_semantic_click_requires_real_lock_and_dispatch():
    """``gui.click`` must fail closed with no lock, and never report dry-run as ok."""
    backend = _SemanticDryRunBackend()
    ad.set_backend_resolver(lambda: backend)

    receipt = ad.dispatch(
        "gui.click",
        args={"text": "Dup Action"},
        target_ref={"selector_hint": {"text": "Dup Action"}},
        request_id="r37-semantic-click",
    )

    assert receipt.code != ad.CODE_OK, (
        "gui.click ran with locked:false and a dry-run payload; "
        f"code={receipt.code!r} result={receipt.result!r}"
    )
    assert not (receipt.result or {}).get("method") == "dry_run"
