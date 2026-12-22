"""Deterministic, intentionally thin pytest projection."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from target.action_catalog import CATALOG_VERSION, catalog_digest
from target.recording.models import RecordingModelError

from .models import GoldenTrace
from .trajectory_layout import from_manifest, from_revision


def safe_test_name(name: str) -> str:
    value = re.sub(r"[^0-9A-Za-z_]+", "_", name).strip("_").lower()
    if not value or value[0].isdigit():
        value = "recorded_" + value
    return value


def render_pytest_ini() -> str:
    """Make the directory its own pytest root.

    Without it the test inherits whatever marker filter the surrounding
    repository configures — `edr-ga` deselects anything unmarked — and a
    delivered recording silently runs zero tests instead of replaying.
    """
    return (
        "[pytest]\n"
        "# This directory is a standalone deliverable: it must not inherit a\n"
        "# marker filter that would deselect the replay it exists to run.\n"
        "addopts =\n"
    )


def render_conftest() -> str:
    """The fixture the generated test needs, beside the test that needs it.

    A recording directory is the deliverable: it has to be runnable with plain
    `pytest <dir>` and nothing else, so the fixture that builds the replay
    runtime ships with it rather than living in a suite the directory is not
    part of.
    """
    return (
        '"""Target wiring for the generated replay test.\n\n'
        "Run with:  pytest <this directory>\n\n"
        "`edr-ga` must be importable — install it, or set PYTHONPATH to the\n"
        "repository root.\n\n"
        "    EDR_WD_CONFIG   target config path (default config/targets.local.json)\n"
        "    EDR_WD_TARGET   target name        (default: the config's default_target)\n"
        "    EDR_WD_PROFILE  execution profile  (default: golden binding, then target app)\n"
        "    EDR_WD_REPLAY_MODE  replay mode    (default: semantic_first for image-only\n"
        "                        clicks, otherwise semantic_only)\n"
        '"""\n\n'
        "import json\n"
        "import os\n"
        "from pathlib import Path\n\n"
        "import pytest\n\n"
        "from agent.recording.replay import load_golden_trace\n"
        "from agent.recording.runtime import build_replay_runtime\n"
        "from agent.subagent.target_agent import TargetSubAgent\n"
        "from agent.target_config import TargetConfig\n\n\n"
        "@pytest.fixture(scope=\"session\")\n"
        "def edr_ga_golden():\n"
        "    return load_golden_trace(Path(__file__).parent / \"golden-trace.json\")\n\n\n"
        "@pytest.fixture(scope=\"session\")\n"
        "def edr_ga_target(edr_ga_golden):\n"
        "    config = TargetConfig(os.environ.get(\"EDR_WD_CONFIG\"))\n"
        "    target = os.environ.get(\"EDR_WD_TARGET\") or config.get_default_target()\n"
        "    if not target:\n"
        "        pytest.skip('no replay target configured')\n"
        "    agent = TargetSubAgent(target, config=config)\n"
        "    ready = agent.ensure_ready()\n"
        "    if not ready.get(\"ok\"):\n"
        "        pytest.fail(\"configured replay target is not reachable\", pytrace=False)\n"
        "    profile = (\n"
        "        os.environ.get(\"EDR_WD_PROFILE\")\n"
        "        or edr_ga_golden.environment.get(\"profile\")\n"
        "        or config.get_target_app_profile(target)\n"
        "        or \"default\"\n"
        "    )\n"
        "    image_only = any(\n"
        "        step.action_id in {\"gui.click\", \"gui.click_target\"}\n"
        "        and step.selector is not None and not step.selector.control\n"
        "        and step.selector.visual is not None\n"
        "        for step in (*edr_ga_golden.steps, *edr_ga_golden.cleanup)\n"
        "    )\n"
        "    replay_mode = (os.environ.get(\"EDR_WD_REPLAY_MODE\")\n"
        "                   or (\"semantic_first\" if image_only else \"semantic_only\"))\n"
        "    return build_replay_runtime(\n"
        "        agent,\n"
        "        edr_ga_golden,\n"
        "        profile=profile,\n"
        "        replay_mode=replay_mode,\n"
        "        asset_root=Path(__file__).parent,\n"
        "    )\n"
    )


def render_pytest(name: str) -> str:
    function_name = "test_" + safe_test_name(name)
    return (
        "from agent.recording.replay import replay_golden_trace\n\n\n"
        f"def {function_name}(edr_ga_target, edr_ga_golden):\n"
        "    result = replay_golden_trace(edr_ga_target, edr_ga_golden)\n"
        "    assert result.task_success, result.summary\n"
    )


def preflight_pinned_trace(golden: GoldenTrace, root: Path, replay_mode: str) -> None:
    """Validate the fixed replay inputs locally before connecting to a target."""
    if replay_mode not in {"semantic_only", "semantic_first", "visual_only"}:
        raise ValueError(f"unsupported replay mode: {replay_mode!r}")
    if golden.window_sequence is None or golden.status != "ready":
        raise RecordingModelError(
            "pytest_export_trace_not_ready", "a ready v3 trajectory is required",
            path="golden.status",
        )
    validate_workflow(golden, root, replay_mode)


def validate_workflow(golden: GoldenTrace, root: Path, replay_mode: str) -> None:
    if golden.status != "ready" or replay_mode not in {"semantic_only", "semantic_first", "visual_only"}:
        raise ValueError("expected a ready workflow and a supported replay mode")
    if not golden.steps:
        raise RecordingModelError(
            "pytest_export_trace_empty", "a regression needs at least one action or assertion",
            path="golden.steps",
        )
    if (golden.catalog.get("version") != CATALOG_VERSION
            or golden.catalog.get("digest") != catalog_digest()):
        raise RecordingModelError(
            "golden_catalog_mismatch", "golden trace catalog binding differs from the replay runtime",
            path="golden.catalog",
        )
    if replay_mode == "semantic_only":
        for step in (*golden.steps, *golden.cleanup):
            selector = step.selector
            if (step.action_id in {"gui.click", "gui.click_target"} and selector
                    and selector.visual and not selector.control):
                raise RecordingModelError(
                    "replay_selector_semantic_missing",
                    "image-only click requires semantic_first or visual_only replay",
                    path=f"golden.steps.{step.step_id}.selector",
                )
    else:
        from .runtime import validate_visual_assets

        validate_visual_assets(golden, root, replay_mode)


def export_v3_pytest(trajectory_root: str | Path, *, replay_mode: str) -> Path:
    """Publish a portable pytest entry next to the trajectory's immutable data."""
    root = Path(trajectory_root).expanduser().resolve()
    trace = from_manifest(root)
    revision = trace.parent.name
    if trace != from_revision(root, revision):
        raise ValueError("the manifest must point to a canonical v3 revision")
    data = trace.read_bytes()
    golden = GoldenTrace.from_dict(json.loads(data.decode("utf-8")))
    preflight_pinned_trace(golden, root, replay_mode)

    digest = hashlib.sha256(data).hexdigest()
    destination = root / "tests" / revision / replay_mode
    if destination.resolve() != destination:
        raise ValueError("pytest export path must not contain symbolic links")
    test_file = destination / "test_trajectory.py"
    source = (
        '"""Run a pinned edr-ga trajectory against the configured test target."""\n'
        "import os\n"
        "from pathlib import Path\n\n"
        "import pytest\n\n"
        "from agent.cli import main\n\n\n"
        "def test_trajectory():\n"
        '    target = os.environ.get("EDR_WD_TARGET", "").strip()\n'
        '    if not target:\n'
        '        pytest.fail("set EDR_WD_TARGET to the test target", pytrace=False)\n'
        '    root = Path(__file__).resolve().parents[3]\n'
        '    exit_code = main(["--target", target, "replay", str(root),\n'
        f'                      "--revision", {revision!r},\n'
        f'                      "--trace-sha256", {digest!r},\n'
        f'                      "--replay-mode", {replay_mode!r}])\n'
        '    assert exit_code == 0, "edr-ga replay failed; see captured output"\n'
    )
    config = render_pytest_ini()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".pytest-", dir=destination.parent) as staging:
        pending = Path(staging) / "export"
        pending.mkdir()
        (pending / test_file.name).write_text(source, encoding="utf-8")
        (pending / "pytest.ini").write_text(config, encoding="utf-8")
        try:
            pending.rename(destination)
        except OSError:
            if not destination.is_dir():
                raise
            if (not test_file.is_file() or not (destination / "pytest.ini").is_file()
                    or test_file.read_text(encoding="utf-8") != source
                    or (destination / "pytest.ini").read_text(encoding="utf-8") != config):
                raise ValueError(f"conflicting pytest export already exists: {destination}")
    return test_file
