"""Generated pytest uses the v3 compiler, transport and server with a fake OS."""

import copy
from dataclasses import replace
import json
from pathlib import Path
import runpy
import subprocess
import sys

import pytest

from core import cli
from core.recording.trajectory_layout import TrajectoryLayout
from test_case.test_recording.test_replay import _MCPAgent, _v3_cli_env
from test_case.test_recording.test_v3_real_server_adapter import (
    _checkbox_backend, _compile_effect_golden, _compile_golden, _fake_backend_for, _install_fake_os,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("scenario, expected_actions, blocked_at", [
    ("normal", ["btnApply", "logRow", "btnBack"], None),
    ("dialog_never_appears", ["btnApply"], "step-0001"),
    ("same_title_dialogs_appear", ["btnApply"], "step-0001"),
    ("dialog_does_not_close", ["btnApply", "logRow"], "step-0002"),
    ("duplicate_control", [], "step-0001"),
    ("control_missing", [], "step-0001"),
    ("control_disabled", [], "step-0001"),
    ("control_disables_after_observation", [], "step-0001"),
    ("dry_run_click", ["btnApply"], "step-0001"),
    ("reply_lost_after_click", ["btnApply"], "step-0001"),
])
def test_generated_script_checks_dialog_lifecycle_and_stops_unsafe_followups(
        monkeypatch, tmp_path, capsys, scenario, expected_actions, blocked_at):
    agent = _MCPAgent()
    _v3_cli_env(monkeypatch, tmp_path, agent)
    backend = _fake_backend_for("a_b_a")
    controls = backend._windows["100"]["extra_controls"]
    if scenario == "duplicate_control":
        controls.append(copy.copy(controls[0]))
    if scenario == "control_missing":
        del controls[0]
    _install_fake_os(monkeypatch, backend)
    if scenario in {"control_disabled", "control_disables_after_observation"}:
        read_tree = backend.dump_tree
        disabled = scenario == "control_disabled"
        call_tool = agent.call_tool

        def disable_before_dispatch(name, arguments, timeout=None):
            nonlocal disabled
            if name == "focus_bound_window" and arguments.get("action_id"):
                disabled = True
            return call_tool(name, arguments, timeout=timeout)

        monkeypatch.setattr(agent, "call_tool", disable_before_dispatch)

        def disabled_tree(*args, **kwargs):
            observed = read_tree(*args, **kwargs)
            for row in observed.get("controls", []):
                if disabled and row.get("automation_id") == "btnApply":
                    row["is_enabled"] = False
            return observed

        monkeypatch.setattr(backend, "dump_tree", disabled_tree)
    click = backend.click
    actions = []

    def click_with_boundary(**kwargs):
        control = kwargs.get("automation_id")
        actions.append((control, backend._gui.main_window.window_text()))
        if scenario == "dry_run_click":
            return {"ok": True, "method": "dry_run"}
        response = click(**kwargs)
        if control == "btnApply" and scenario == "dialog_never_appears":
            backend._windows["200"]["visible"] = False
        if control == "btnApply" and scenario == "same_title_dialogs_appear":
            backend._windows["300"] = copy.deepcopy(backend._windows["200"])
        if control == "logRow" and scenario == "dialog_does_not_close":
            backend._windows["200"]["visible"] = True
        return response

    monkeypatch.setattr(backend, "click", click_with_boundary)
    if scenario == "reply_lost_after_click":
        call_tool = agent.call_tool

        def drop_action_reply(name, arguments, timeout=None):
            response = call_tool(name, arguments, timeout=timeout)
            if name == "focus_bound_window" and arguments.get("action_id"):
                raise TimeoutError("test lost the response after dispatch")
            return response

        monkeypatch.setattr(agent, "call_tool", drop_action_reply)
    monkeypatch.setenv("EDR_WD_TARGET", "win-dev")
    layout = TrajectoryLayout.create(tmp_path, scenario)
    layout.write_revision_trace("REV-0001", _compile_effect_golden().to_dict())
    assert cli.main(["record", "export-pytest", str(layout.root)]) == 0
    script = Path(json.loads(capsys.readouterr().out)["testFile"])
    generated_test = runpy.run_path(str(script))["test_trajectory"]

    if blocked_at:
        with pytest.raises(AssertionError, match="edr-ga replay failed"):
            generated_test()
    else:
        generated_test()

    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is (blocked_at is None)
    assert result["blockedAt"] == blocked_at
    assert actions == [(action, "Log Center" if action == "logRow" else "logo1")
                       for action in expected_actions]
    assert result["end"]["ok"] is True
    report = json.loads((Path(result["ledgerRoot"]) / "report.json").read_text())
    if blocked_at:
        assert report["outcome"] != "pass"
        assert report["failedStep"]["stepId"] == blocked_at
        if scenario == "reply_lost_after_click":
            assert report["outcome"] == "unknown"
            assert result["steps"][0]["receiptCode"] == "window_binding_dispatch_unknown"
        if scenario in {"dry_run_click", "control_disabled", "control_disables_after_observation"}:
            assert not backend.dispatch_calls
            assert result["steps"][0]["receiptCode"] == (
                "gui_action_dry_run" if scenario == "dry_run_click" else "target_disabled"
            )
    else:
        assert report["outcome"] == "pass"
        assert [step["windowId"] for step in report["steps"]] == ["W1", "W2", "W1"]


def test_failed_assertion_in_generated_script_stops_input(monkeypatch, tmp_path, capsys):
    agent = _MCPAgent()
    _v3_cli_env(monkeypatch, tmp_path, agent)
    backend = _checkbox_backend(False)
    _install_fake_os(monkeypatch, backend)
    monkeypatch.setenv("EDR_WD_TARGET", "win-dev")

    golden, _, _ = _compile_golden("same_window")
    first = replace(golden.steps[0], action_id=None, args={}, verifiers=({
        "type": "checked", "expected": True, "match": {"automation_id": "btnApply"},
        "timeoutSeconds": 0.2,
    },))
    layout = TrajectoryLayout.create(tmp_path, "checkbox gate")
    layout.write_revision_trace("REV-0001", replace(golden, steps=(first, *golden.steps[1:])).to_dict())
    assert cli.main(["record", "export-pytest", str(layout.root)]) == 0
    script = json.loads(capsys.readouterr().out)["testFile"]
    with pytest.raises(AssertionError, match="edr-ga replay failed"):
        runpy.run_path(script)["test_trajectory"]()
    result = json.loads(capsys.readouterr().out)
    assert result["blockedAt"] == first.step_id
    assert not backend.dispatch_calls
    assert result["failedStep"]["outcome"] == "fail"


@pytest.mark.parametrize("scenario, error_code", [
    ("empty", "pytest_export_trace_empty"),
    ("catalog_changed", "golden_catalog_mismatch"),
])
def test_export_refuses_empty_or_incompatible_trace(tmp_path, capsys, scenario, error_code):
    doc = _compile_effect_golden().to_dict()
    if scenario == "empty":
        doc.update(entry=None, steps={})
        doc["windowSequence"]["steps"] = []
    else:
        doc["catalog"]["digest"] = "sha256:" + "0" * 64
    layout = TrajectoryLayout.create(tmp_path, scenario)
    layout.write_revision_trace("REV-0001", doc)
    assert cli.main(["record", "export-pytest", str(layout.root)]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == error_code
    assert not (layout.root / "tests").exists()


def test_two_exported_scripts_can_be_collected_in_one_pytest_invocation(tmp_path, capsys):
    doc = _compile_effect_golden().to_dict()
    scripts = []
    for name in ("first flow", "second flow"):
        layout = TrajectoryLayout.create(tmp_path, name)
        layout.write_revision_trace("REV-0001", {**doc, "name": name})
        assert cli.main(["record", "export-pytest", str(layout.root)]) == 0
        scripts.append(json.loads(capsys.readouterr().out)["testFile"])
    run = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q",
                          "--import-mode=importlib", "-o", "addopts=", *scripts],
                         cwd=Path(__file__).resolve().parents[2] / "scripts", capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "2 tests collected" in run.stdout
