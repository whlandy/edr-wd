"""CLI contracts that replace ad-hoc MCP helper scripts."""

import json
from types import SimpleNamespace

from agent import cli


class _FakeAgent:
    def __init__(self):
        self.calls = []

    def ensure_ready(self):
        return {"ok": True}

    def tools_list(self):
        return {"ok": True, "tools": [{"name": "activate_edr"}]}

    def call_tool(self, name, arguments=None, timeout=None):
        self.calls.append((name, arguments or {}, timeout))
        if name == "activate_edr":
            return {"ok": True, "already_open": False}
        if name == "is_window_open":
            return {"ok": True, "found": True, "windows": [{"title": "华为HiSec Endpoint"}]}
        if name == "connect":
            return {"ok": True}
        if name == "screenshot":
            return {"ok": True, "image_b64": "png-data"}
        return {"ok": True}


def test_open_edr_uses_exact_main_window_and_persists_screenshot(monkeypatch, capsys):
    agent = _FakeAgent()
    monkeypatch.setattr(cli, "_target_agent", lambda *_args: agent)
    monkeypatch.setattr(
        cli,
        "_save_screenshot_result",
        lambda _result, _target: {"run_dir": "/tmp/report", "screenshot": {"path": "main.png"}},
    )

    exit_code = cli.main(["--target", "win-dev", "open-edr"])
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert output["ok"] is True
    connect = next(call for call in agent.calls if call[0] == "connect")
    assert connect[1]["process_name"] == "EDRClient.exe"
    # pattern derived from the windows_hisec main role spec (live EDR
    # builds may present the main window as "logo1" or the English UI
    # title "Huawei HiSec Endpoint")
    assert connect[1]["title_re"] == "^(EDRClient|华为HiSec Endpoint|Huawei HiSec Endpoint|logo1)$"
    assert output["agent_artifact"]["screenshot"]["path"] == "main.png"


def test_open_app_selects_non_edr_profile_and_redacted_observation(monkeypatch, capsys):
    class Config:
        def __init__(self, _path=None):
            pass
        def get_target_platform(self, _target):
            return "windows"
        def get_target_app_profile(self, _target):
            return "windows_notepad"
    class Agent(_FakeAgent):
        state = SimpleNamespace(backend_kind="uia")
        def call_tool(self, name, arguments=None, timeout=None):
            self.calls.append((name, arguments or {}, timeout))
            if name == "begin_product_run":
                return {"ok": True, "run_token": "token"}
            if name == "observe_window_bundle":
                return {"ok": True, "screenshot_redacted": True,
                        "screenshot_b64": "redacted-png", "observation_id": "obs"}
            return {"ok": True}
    agent = Agent()
    monkeypatch.setattr(cli, "TargetConfig", Config)
    monkeypatch.setattr(cli, "_target_agent", lambda *_args: agent)
    monkeypatch.setattr(cli, "_save_screenshot_result", lambda result, target: {
        "target": target, "redacted_payload": result["image_b64"],
    })
    exit_code = cli.main(["--target", "win-dev", "open-app"])
    output = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert output["profile_id"] == "windows_notepad"
    assert output["agent_artifact"]["redacted_payload"] == "redacted-png"
    assert [call[0] for call in agent.calls] == [
        "activate_product_app", "begin_product_run", "focus_window_role",
        "observe_window_bundle", "end_product_run",
    ]


def test_tools_command_returns_normalized_tool_array(monkeypatch, capsys):
    agent = _FakeAgent()
    monkeypatch.setattr(cli, "_target_agent", lambda *_args: agent)

    exit_code = cli.main(["--target", "win-dev", "tools"])
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert output == {"ok": True, "tools": [{"name": "activate_edr"}]}


def test_file_upload_cli_enables_scp_fallback_by_default(monkeypatch, capsys):
    captured = {}

    def fake_upload(target, local_path, relative_path, **kwargs):
        captured.update({
            "target": target,
            "local_path": local_path,
            "relative_path": relative_path,
            **kwargs,
        })
        return {"ok": True, "transport": "scp"}

    monkeypatch.setattr(cli, "upload_file", fake_upload)
    exit_code = cli.main([
        "--target", "win-dev", "file-upload", "./a.bin", "cases/a.bin",
    ])
    output = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert output["transport"] == "scp"
    assert captured["allow_scp_fallback"] is True


def test_file_download_cli_can_disable_scp_fallback(monkeypatch, capsys):
    captured = {}

    def fake_download(target, relative_path, local_path, **kwargs):
        captured.update({
            "target": target,
            "relative_path": relative_path,
            "local_path": local_path,
            **kwargs,
        })
        return {"ok": True, "transport": "mcp"}

    monkeypatch.setattr(cli, "download_file", fake_download)
    exit_code = cli.main([
        "--target", "win-dev", "file-download", "results/a.bin", "./a.bin",
        "--no-scp-fallback",
    ])
    output = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert output["transport"] == "mcp"
    assert captured["allow_scp_fallback"] is False
