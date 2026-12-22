"""D88 guard: v3 execution must not hardcode the Windows backend.

D87 fixed `scripts/core/cli.py:_v3_capability`, but the controlled execution chain in
`scripts/core/recording/execution_ledger.py` still asked for
`get_capability(profile_id, "windows_pywinauto")` in three places, so every
macOS v3 replay died with `product_profile_unknown: macos_calculator/
windows_pywinauto` before any GUI action. The resolver must follow the
installed profile's own backend and still reject unknown profiles.
"""
import pytest

from core.recording.execution_ledger import (
    _backend_for_profile,
    _product_digest,
    _product_digest as _digest,
)


def test_macos_profile_resolves_to_macos_backend():
    assert _backend_for_profile("macos_calculator") == "macos_accessibility"
    assert _backend_for_profile("macos_hisec") == "macos_accessibility"


def test_windows_profile_still_resolves_to_windows_backend():
    assert _backend_for_profile("windows_hisec") == "windows_pywinauto"


def test_unknown_profile_refuses():
    with pytest.raises(ValueError) as exc:
        _backend_for_profile("no_such_profile")
    assert "product_profile_unknown" in str(exc.value)


def test_product_digest_defaults_to_windows_hisec_unchanged():
    # The default argument must keep the historical Windows digest so the
    # Windows path is byte-identical to before the refactor.
    assert _digest() == _product_digest("windows_hisec")


def test_macos_digest_derives_from_macos_backend():
    windows = _product_digest("windows_hisec")
    calculator = _product_digest("macos_calculator")
    assert len(calculator) == len(windows)
    assert calculator != windows
