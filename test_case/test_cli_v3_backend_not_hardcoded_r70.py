"""D87 LIVING guard: the CLI replay path must not assume the Windows backend.

Round 47/48 proved `scripts/core/recording/execution_ledger.py` (D88) no longer
hardcodes `windows_pywinauto`, but the ACTUAL replay entry —
`scripts/core/cli.py:_cmd_replay_v3` (and `_recover_validation_replay`) — resolves the
v3 capability through `_v3_capability(profile, _v3_backend_for_profile(profile))`.
No guard imported that CLI resolver, so a regression there (e.g. dropping the
second argument and falling back to the `windows_pywinauto` default) would go
uncaught while r47 stays green.

This guard drives the real `core.cli` module functions — reverting the
resolver (or letting `_v3_capability` hardcode the default) turns it red.
"""
from __future__ import annotations

import inspect

import pytest

import core.cli as cli
from target.product_profiles import INSTALLED_PRODUCT_SPECS


def test_cli_resolver_follows_the_installed_profile_backend():
    for profile_id in ("macos_calculator", "macos_hisec"):
        assert cli._v3_backend_for_profile(profile_id) == "macos_accessibility", (
            f"{profile_id} is a macOS profile; the CLI replay path must not "
            "assume the Windows backend")
    if any(pid == "windows_hisec" for pid, _ in INSTALLED_PRODUCT_SPECS):
        assert cli._v3_backend_for_profile("windows_hisec") == "windows_pywinauto"


def test_cli_resolver_refuses_unknown_profile():
    with pytest.raises(ValueError) as exc:
        cli._v3_backend_for_profile("no_such_profile_r70")
    assert "product_profile_unknown" in str(exc.value)


def test_cli_v3_capability_is_resolved_for_the_macos_profile():
    """The live regression: pre-fix, resolving a macOS profile asked the
    Windows backend and raised `product_profile_unknown` (or produced a
    Windows digest) before any GUI action."""
    cap = cli._v3_capability("macos_calculator",
                            cli._v3_backend_for_profile("macos_calculator"))
    assert cap.backend == "macos_accessibility"
    assert cap.profile_id == "macos_calculator"


def test_replay_call_sites_use_the_resolver_not_the_default():
    """Wiring check: the resolver existing is not enough — both v3 call sites
    must pass the profile-derived backend, otherwise the default
    `windows_pywinauto` silently applies."""
    for fn_name in ("_cmd_replay_v3", "_recover_validation_replay"):
        fn = getattr(cli, fn_name)
        source = inspect.getsource(fn)
        assert "_v3_backend_for_profile(" in source, (
            f"core.cli.{fn_name} does not pass the profile-derived backend "
            "to _v3_capability; the Windows default would silently apply")


def test_default_backend_is_still_windows_for_the_windows_profile():
    """Positive control: the resolver must not have over-corrected — a
    Windows profile still resolves to the Windows backend and its digest is
    unchanged in shape."""
    if not any(pid == "windows_hisec" for pid, _ in INSTALLED_PRODUCT_SPECS):
        pytest.skip("windows_hisec not installed in this checkout")
    cap = cli._v3_capability("windows_hisec",
                             cli._v3_backend_for_profile("windows_hisec"))
    assert cap.backend == "windows_pywinauto"
