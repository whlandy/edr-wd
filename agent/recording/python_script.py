"""One-file Python workflows using the same guarded executor as the CLI."""

from __future__ import annotations

import base64
import json
import pprint
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from .generate_pytest import validate_workflow
from .models import GoldenTrace
from .trajectory_layout import from_manifest, from_revision


_PNG = r"(?:assets/(?:sha256/)?)?[a-zA-Z0-9_.-]+\.png"


def export_python(folder, output, mode="semantic_only"):
    source_path = Path(folder).expanduser().resolve()
    if source_path.is_dir():
        root = source_path
        trace = from_manifest(root)
        if trace != from_revision(root, trace.parent.name):
            raise ValueError("expected a canonical v3 revision")
    else:
        trace, root = source_path, source_path.parent
    workflow = json.loads(trace.read_text(encoding="utf-8"))
    golden = GoldenTrace.from_dict(workflow)
    validate_workflow(golden, root, mode)
    assets = {}
    if mode != "semantic_only":
        for step in (*golden.steps, *golden.cleanup):
            visual = step.selector and step.selector.visual
            if not visual:
                continue
            for key in ("template", "contextTemplate"):
                name = visual.get(key)
                if name:
                    path = root / name
                    if not re.fullmatch(_PNG, name) or path.resolve() != path:
                        raise ValueError("expected a canonical PNG asset")
                    assets[name] = base64.b64encode(path.read_bytes()).decode("ascii")

    destination = Path(output).expanduser()
    if destination.suffix != ".py":
        raise ValueError("choose a new .py file")
    source = f'''"""EDR workflow. Install edr-gui-automation and pass --target NAME."""
import argparse

# Review steps, selectors, assertions and cleanup before running.
WORKFLOW = {pprint.pformat(workflow, sort_dicts=False, width=100)}
MODE = {mode!r}
ASSETS = {assets!r}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True)
    parser.add_argument("--config")
    parser.add_argument("--confirm-action", action="append", default=[])
    args = parser.parse_args()
    from agent.recording.python_script import run_python
    return run_python(WORKFLOW, ASSETS, MODE, args.target, args.config, args.confirm_action)


if __name__ == "__main__":
    raise SystemExit(main())
'''
    compile(source, str(destination), "exec")
    with destination.open("x", encoding="utf-8") as handle:
        handle.write(source)
    return destination.resolve()


def run_python(workflow, assets, mode, target, config=None, confirmations=()):
    """Materialize private replay inputs only for the lifetime of the run."""
    from agent.cli import main

    if not target.strip():
        raise ValueError("explicit target required")
    with TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        for name, encoded in assets.items():
            if not re.fullmatch(_PNG, name):
                raise ValueError("invalid asset path")
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(encoded, validate=True))
        validate_workflow(GoldenTrace.from_dict(workflow), root, mode)
        trace = root / "golden-trace.json"
        trace.write_text(json.dumps(workflow, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        options = ["--config", config] if config else []
        confirm = [arg for action in confirmations for arg in ("--confirm-action", action)]
        return main([*options, "--target", target, "replay", str(trace),
                     "--replay-mode", mode, *confirm])
