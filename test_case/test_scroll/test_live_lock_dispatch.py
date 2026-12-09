"""Real dispatcher regression: a scroll plan must carry live lock evidence."""
import pytest
import action_dispatcher as ad
from scroll.actions import DispatcherAdapter, PlannedAction

pytestmark = pytest.mark.unit


class _Backend:
    """Records backend executions so refusals can be checked for zero side
    effects (the backend must not run at all when the lock evidence fails)."""
    backend_kind = 'macos_accessibility'

    def __init__(self, held=True, verify_result=None, verify_raises=None,
                 state_raises=None):
        self._held = held
        self._verify_result = verify_result
        self._verify_raises = verify_raises
        self._state_raises = state_raises
        self.executions = []

    def get_window_lock(self):
        if self._state_raises is not None:
            raise self._state_raises
        return {'ok': True, 'locked': self._held}

    def verify_window_lock(self, activate=True):
        assert activate is False
        if self._verify_raises is not None:
            raise self._verify_raises
        return dict(self._verify_result)

    def scroll(self, **kwargs):
        self.executions.append(kwargs)
        return {'ok': True}


def _dispatch(backend):
    ad.cache_clear()
    ad.set_backend_resolver(lambda: backend)
    try:
        return DispatcherAdapter().execute(PlannedAction(
            action_id='pointer.scroll', args={'clicks': -3}))
    finally:
        ad.cache_clear()
        ad.set_backend_resolver(None)


@pytest.mark.parametrize('held,verified,raises,expected', [
    (True,True,False,True), (False,True,False,False),
    (True,False,False,False), (True,True,True,False),
])
def test_real_adapter_requires_verified_lock(held, verified, raises, expected):
    calls = []
    class Backend:
        backend_kind = 'macos_accessibility'
        def get_window_lock(self):
            return {'ok':True,'locked':held}
        def verify_window_lock(self, activate=True):
            assert activate is False
            if raises:
                raise RuntimeError('window disappeared')
            return {'ok': verified, 'locked': held}
        def scroll(self, **kwargs):
            calls.append(kwargs)
            return {'ok':True}
    ad.cache_clear()
    ad.set_backend_resolver(Backend)
    try:
        receipt = DispatcherAdapter().execute(PlannedAction(
            action_id='pointer.scroll', args={'clicks':-3}))
        assert receipt.ok is expected
        assert bool(calls) is expected
        if not expected:
            assert receipt.code == 'precondition_failed'
            assert 'window_lock' in receipt.missing
            assert calls == []  # refusal ⇒ zero backend execution
    finally:
        ad.cache_clear()
        ad.set_backend_resolver(None)


@pytest.mark.parametrize('verify_result,expected', [
    ({'ok': True, 'locked': True}, True),    # normal hold: proceed
    ({'ok': True, 'locked': False}, False),  # lock lost between the two reads
    ({'ok': False, 'locked': True}, False),  # verification refused
    ({'ok': True}, False),                   # `locked` field missing
    ({'locked': True}, False),               # `ok` field missing
    ({}, False),                             # empty payload proves nothing
])
def test_latest_verification_must_report_ok_and_locked_true(verify_result, expected):
    """R11 P1: the stale initial read said locked=True, but the fresh
    verify_window_lock(activate=False) result is authoritative. ok=True with
    locked=False (or a missing field) must refuse; only ok=True AND
    locked=True authorizes the backend call."""
    backend = _Backend(verify_result=verify_result)
    receipt = _dispatch(backend)

    assert receipt.ok is expected
    if expected:
        assert len(backend.executions) == 1
    else:
        assert receipt.code == 'precondition_failed'
        assert 'window_lock' in receipt.missing
        assert backend.executions == []  # refusal ⇒ zero backend execution


def test_verify_window_lock_exception_refuses_without_backend_execution():
    backend = _Backend(verify_raises=RuntimeError('window disappeared'))
    receipt = _dispatch(backend)

    assert receipt.ok is False
    assert receipt.code == 'precondition_failed'
    assert backend.executions == []


def test_lock_state_read_exception_refuses_without_backend_execution():
    backend = _Backend(state_raises=RuntimeError('lock state unavailable'))
    receipt = _dispatch(backend)

    assert receipt.ok is False
    assert receipt.code == 'precondition_failed'
    assert backend.executions == []
