from pathlib import Path
import json
import runpy
import shutil
import subprocess
import sys

import pytest

from agent import cli
from agent.recording.trajectory_layout import TrajectoryLayout
from test_case.test_recording.test_replay import _MCPAgent, _v3_cli_env
from test_case.test_recording.test_v3_real_server_adapter import (
    _compile_effect_golden, _fake_backend_for, _install_fake_os,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("missing", [False, True])
def test_one_file_without_recording(monkeypatch, tmp_path, capsys, missing):
    _v3_cli_env(monkeypatch, tmp_path, _MCPAgent())
    backend = _fake_backend_for("a_b_a")
    if missing:
        backend._windows["100"]["extra_controls"].clear()
    _install_fake_os(monkeypatch, backend)
    layout = TrajectoryLayout.create(tmp_path, "portable")
    layout.write_revision_trace("REV-0001", _compile_effect_golden().to_dict())
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "workflow.py"
    args = ["record", "export-python", str(layout.root), "--output", str(script)]
    assert cli.main(args) == 0
    original = script.read_bytes()
    assert cli.main(args) != 0
    assert script.read_bytes() == original
    capsys.readouterr()
    shutil.rmtree(layout.root)
    assert subprocess.run([sys.executable, "-I", str(script), "--help"]).returncode == 0
    monkeypatch.setattr(sys, "argv", [str(script), "--target", "win-dev"])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(script), run_name="__main__")
    assert (exit_info.value.code == 0) is (not missing)
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is (not missing)
    assert len(result["steps"]) == (1 if missing else 3)
    if missing:
        assert not backend.dispatch_calls


def test_flat_script_and_incomplete_trace(monkeypatch, tmp_path, capsys):
    from dataclasses import replace
    from target.action_catalog import CATALOG_VERSION, catalog_digest
    from agent.recording.models import RecordedStep
    from test_case.test_recording.test_replay import _golden, _selector

    golden = replace(_golden(RecordedStep("step-0001", "gui.click", {}, _selector())),
                     catalog={"version": CATALOG_VERSION, "digest": catalog_digest()})
    path = tmp_path / "golden-trace.json"
    script = tmp_path / "flow.py"
    args = ["record", "export-python", str(path), "--output", str(script)]
    path.write_text(json.dumps(dict(golden.to_dict(), steps=[])))
    assert cli.main(args) != 0 and not script.exists()
    path.write_text(json.dumps(golden.to_dict()))
    assert cli.main(args) == 0
    path.unlink()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_target_agent", lambda *_: _MCPAgent())
    monkeypatch.setattr(sys, "argv", [str(script), "--target", "win-dev", "--confirm-action", "gui.click"])
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(script), run_name="__main__")
    assert result.value.code == 0


def test_visual_assets_survive_move_and_tampering_blocks_execution(tmp_path, monkeypatch):
    import base64
    import hashlib
    from dataclasses import replace
    from PIL import Image
    from agent.recording.models import RecordedStep
    from agent.recording.python_script import export_python, run_python
    from target.action_catalog import CATALOG_VERSION, catalog_digest
    from test_case.test_recording.test_replay import _golden, _selector

    image = tmp_path / "template.png"
    Image.new("RGB", (10, 10)).save(image)
    data = image.read_bytes()
    selector = replace(_selector(), visual={
        "template": image.name, "redacted": True,
        "elementSha256": "sha256:" + hashlib.sha256(data).hexdigest(),
    })
    golden = replace(_golden(RecordedStep("step-0001", "gui.click", {}, selector)),
                     catalog={"version": CATALOG_VERSION, "digest": catalog_digest()})
    path = tmp_path / "golden-trace.json"
    path.write_text(json.dumps(golden.to_dict()))
    script = export_python(path, tmp_path / "flow.py", "semantic_first")
    image.unlink()
    path.unlink()
    module = runpy.run_path(str(script))

    def verify(args):
        root = Path(args[args.index("replay") + 1]).parent
        assert (root / image.name).read_bytes() == data
        return 0

    monkeypatch.setattr(cli, "main", verify)
    assert run_python(module["WORKFLOW"], module["ASSETS"], module["MODE"], "lab") == 0
    with pytest.raises(ValueError, match="digest"):
        run_python(module["WORKFLOW"], {image.name: base64.b64encode(b"tamper")},
                   module["MODE"], "lab")


def test_explicit_config_reaches_nested_lifecycle_clients(monkeypatch, tmp_path):
    from agent.target_config import TargetConfig

    def write_config(name):
        path = tmp_path / (name + ".json")
        path.write_text(json.dumps({"default_target": name, "targets": {name: {}}}))
        return str(path)

    monkeypatch.setenv("EDR_WD_CONFIG", write_config("ambient"))

    def probe(name):
        assert TargetConfig().get_default_target() == name == "chosen"
        return {"ok": True}

    monkeypatch.setattr(cli.target_manager, "probe_target", probe)
    assert cli.main(["--config", write_config("chosen"), "status"]) == 0
    assert TargetConfig().get_default_target() == "ambient"
