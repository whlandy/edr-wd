"""Opt-in local macOS smoke for the registered non-EDR product path."""

from __future__ import annotations

import hashlib
import json
import os
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.products import get_product_adapter, get_product_profile
from agent.recording.generate_pytest import render_pytest
from agent.recording.models import GoldenTrace, RecordedStep, ReplaySelector
from agent.recording.runtime import build_replay_runtime
from target import server
from target.action_catalog import CATALOG_VERSION, catalog_digest


pytestmark = pytest.mark.integration


def test_macos_calculator_activation_lock_and_observation():
    if os.environ.get("EDR_WD_GENERIC_PRODUCT_E2E") != "1":
        pytest.skip("set EDR_WD_GENERIC_PRODUCT_E2E=1 for local GUI smoke")
    if sys.platform != "darwin" or not Path("/System/Applications/Calculator.app").is_dir():
        pytest.skip("Calculator.app is unavailable on this host")
    assert server._backend_kind == "macos_accessibility"
    profile_id = "macos_calculator"
    adapter = get_product_adapter(profile_id, "macos_accessibility")
    profile = get_product_profile(profile_id, "macos_accessibility")
    activated = adapter.activate(
        lambda name, args: json.loads(getattr(server, name)(**args))
    )
    assert activated.get("ok") is True, activated
    started = json.loads(server.begin_product_run(profile_id, profile.digest))
    assert started.get("ok") is True, started
    token = started["run_token"]
    try:
        focused = json.loads(server.focus_window_role("main", token))
        assert focused.get("ok") is True, focused
        bundle = json.loads(server.observe_window_bundle(token, capture_image=False))
        assert bundle.get("ok") is True, bundle
        identity = bundle["window_identity"]
        assert identity["process_name"] in adapter.resolve_window_role("main").process_names
        assert identity["native_id"]
        assert bundle["tree"]["controls"]
        inventory = json.loads(server.observe_product_windows(token))
        assert inventory.get("ok") is True, inventory
        assert any(window["native_id"] == identity["native_id"]
                   and window["role"] == "main"
                   for window in inventory["windows"])
    finally:
        ended = json.loads(server.end_product_run(token))
        assert ended.get("ok") is True, ended


class _LocalCalculatorTarget:
    """Replace transport only. Dispatch, locks and observations use the real desktop."""

    state = SimpleNamespace(backend_kind="macos_accessibility", platform="macos")
    tool_names = (
        "connect", "lock_window", "verify_window_lock", "unlock_window", "get_window_lock",
        "begin_product_run", "end_product_run", "observe_window_bundle", "observe_product_windows",
        "focus_window_role", "focus_window_selector", "execute_action",
    )

    def tools_list(self):
        return {"tools": [{"name": name} for name in self.tool_names]}

    def call_tool(self, name, args, timeout=None):
        if name == "execute_action":
            assert not args.get("action_id", "").startswith(("gui.", "pointer."))
        return json.loads(getattr(server, name)(**args))


def test_generated_pytest_validates_calculator_controls_on_live_desktop(tmp_path):
    if os.environ.get("EDR_WD_GENERIC_PRODUCT_E2E") != "1":
        pytest.skip("set EDR_WD_GENERIC_PRODUCT_E2E=1 for local GUI smoke")
    if sys.platform != "darwin" or not Path("/System/Applications/Calculator.app").is_dir():
        pytest.skip("Calculator.app is unavailable on this host")
    assert server._backend_kind == "macos_accessibility"
    adapter = get_product_adapter("macos_calculator", "macos_accessibility")
    opened = adapter.activate(lambda name, args: json.loads(getattr(server, name)(**args)))
    assert opened.get("ok") is True

    script = tmp_path / "test_calculator_buttons.py"
    script.write_text(render_pytest("calculator buttons"), encoding="utf-8")
    generated = runpy.run_path(str(script))["test_calculator_buttons"]
    for index, button in enumerate(("Equals", "EDRGA_nonexistent_button")):
        golden = GoldenTrace(
            name="calculator buttons",
            source_recording={"schema": "edr.desktop-recording/v1", "sha256": "sha256:" +
                              hashlib.sha256(b"local calculator control assertion").hexdigest()},
            catalog={"version": CATALOG_VERSION, "digest": catalog_digest()},
            environment={"profile": "macos_calculator", "backend": "macos_accessibility"},
            steps=(RecordedStep("step-0001", None, {}, ReplaySelector(
                window={"processName": "Calculator", "titleRegex": "^(Calculator|计算器)$"},
                control={"automationId": button},
            ), verifiers=({"type": "visible", "expected": True,
                           "match": {"automation_id": button}, "timeoutSeconds": 0.7},)),),
            status="ready",
        )
        runtime = build_replay_runtime(
            _LocalCalculatorTarget(), golden, profile="macos_calculator",
            trace_root=tmp_path / f"trace-{index}", timeout=30,
        )
        if index == 0:
            generated(runtime, golden)
        else:
            with pytest.raises(AssertionError):
                generated(runtime, golden)
