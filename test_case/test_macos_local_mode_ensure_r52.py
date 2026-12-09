"""Round 52 guard: a local-mode macOS target must not route `ensure` through SSH.

Reproduced live in round 52 (evidence/round52/D2*, D2e): with a
`connect_mode: local` macOS target whose MCP server process was killed, both
`record status` / `record stop` and `up` failed with

    {"stage": "ensure",
     "error": "SSH auth error: Unsupported auth.type='None'. ..."}

The target has no `ssh` block at all (local = this machine), so the error is
misleading: nothing is wrong with SSH auth, the local server is simply down.

Root cause: `MacOSLifecycle.ensure_server_running` takes `cfg["ssh"]` and calls
`run_ssh(...)` unconditionally, while `probe()` already routes local targets
through `_LocalSession`.  The desired contract, asserted here:

  - local mode: `MacOSLifecycle.ensure_server_running` never calls `run_ssh`
  - local mode: when the port is closed it starts via a local command path and
    reports a structured local failure (never "SSH auth error")
"""

from __future__ import annotations


CFG_LOCAL = {
    "name": "local-mac-ws-test",
    "platform": "macos",
    "mcp": {"port": 8767, "path": "/mcp", "connect_mode": "local"},
    "macos": {
        "root": "/tmp/edr-ga-local-root",
        "launch_name": "com.apple.Terminal",
        "python_path": "/usr/bin/python3",
    },
}
CFG_LOCAL_NO_SSH = CFG_LOCAL  # a local target legitimately has no "ssh" key


def _forbid_ssh(monkeypatch):
    calls: list[str] = []

    def fail_ssh(_ssh_cfg, command, **kwargs):
        calls.append(command)
        raise AssertionError(
            "local-mode ensure must not call run_ssh; got: %r" % (command,)
        )

    monkeypatch.setattr("agent.lifecycle.macos.run_ssh", fail_ssh)
    return calls


def test_local_mode_ensure_does_not_use_ssh_when_port_closed(monkeypatch):
    """Port down on a local target: no SSH, structured local result."""
    from agent.lifecycle.macos import MacOSLifecycle

    monkeypatch.setattr(
        "agent.lifecycle.macos._is_port_listening", lambda *a, **k: False
    )
    calls = _forbid_ssh(monkeypatch)

    lifecycle = MacOSLifecycle()
    result = lifecycle.ensure_server_running(CFG_LOCAL_NO_SSH)

    assert calls == [], "run_ssh was called for a local-mode target"
    assert result.get("ok") is False
    text = repr(result)
    assert "SSH auth error" not in text, (
        "local-mode failure leaked an SSH error: %r" % (result,)
    )


def test_local_mode_ensure_accepts_missing_ssh_block(monkeypatch):
    """A local target with no 'ssh' key must not raise KeyError('ssh')."""
    from agent.lifecycle.macos import MacOSLifecycle

    monkeypatch.setattr(
        "agent.lifecycle.macos._is_port_listening", lambda *a, **k: False
    )
    _forbid_ssh(monkeypatch)

    lifecycle = MacOSLifecycle()
    result = lifecycle.ensure_server_running(CFG_LOCAL_NO_SSH)
    assert result.get("code") != "ssh_failed"
    assert "Unsupported auth.type" not in repr(result)
