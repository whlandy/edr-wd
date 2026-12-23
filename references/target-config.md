# Target Config Reference

Use this reference when adding a target, changing `connect_mode`, or editing
`scripts/core/target_config.py`.

## Config Discovery

In the published Skill, the example and JSON schema live under `assets/`. In the source checkout they live under `config/`. Pass the private file explicitly with `--config` when using an installed CLI.

`TargetConfig` loads runtime config in this order:

1. Explicit `--config` path
2. `EDR_WD_CONFIG`
3. Existing `config/targets.local.json` for older installations and source checkouts
4. `~/.config/edr-gui-automation/targets.local.json` for the published Skill and installed CLI

`assets/targets.example.json` is for `--init` and documentation only. It must
not be used as a real target source.

`assets/targets.schema.json` is the editor schema. The example and generated
config include `$schema`, so compatible editors provide completion and validate
required fields and enums while the file is edited.

Useful commands:

```bash
edr-ga config --init
edr-ga config --guide
edr-ga config --validate
edr-ga config --list
edr-ga config --suggest-names
edr-ga config --rename-target <OLD_TARGET_NAME> --dry-run
edr-ga config --rename-target <OLD_TARGET_NAME>
```

## Minimal Target Shape

Target keys use this canonical format:

```text
<IP第3段>.<IP第4段>-<hostname>-<os版本>
```

Use only the major OS version, such as `win11` or `macos14`; do not include a
Windows build number or release suffix. Hostname and OS version are normalized
to lowercase letters, digits, and hyphens. For example, documentation IP `192.0.2.26`,
hostname `EDR-WIN26`, and OS version `win11` produce
`2.26-edr-win26-win11`.

To migrate an existing local config after adding `identity`, preview and apply
the key rename without printing credentials:

```bash
edr-ga config --suggest-names
edr-ga config --rename-target <OLD_TARGET_NAME> --dry-run
edr-ga config --rename-target <OLD_TARGET_NAME>
```

`probe_target()` reads the live hostname and OS major version through SSH and
compares the observed canonical name with the selected config key. A mismatch
returns `target_identity_mismatch` before deployment continues. Existing
configs without canonical identity remain runnable but report
`verified=false` until migrated.

```json
{
  "default_target": "2.26-edr-win26-win11",
  "targets": {
    "2.26-edr-win26-win11": {
      "platform": "windows",
      "app_profile": "windows_hisec",
      "identity": {
        "hostname": "EDR-WIN26",
        "os_version": "win11"
      },
      "ssh": {
        "host": "<TARGET_IP>",
        "port": 22,
        "user": "<TARGET_USER>",
        "auth": {"type": "password", "password": "<TARGET_PASSWORD>"}
      },
      "mcp": {
        "host": "0.0.0.0",
        "port": 8765,
        "path": "/mcp",
        "connect_mode": "direct",
        "tunnel": {"enabled": false, "local_port": 18765}
      },
      "windows": {
        "python_path": "<REMOTE_PYTHON>",
        "target_root": "<REMOTE_TARGET_ROOT>",
        "task_name": "StartEDRMCP",
        "run_with_highest_privileges": true
      }
    }
  }
}
```

For macOS targets use:

```json
{
  "platform": "macos",
  "app_profile": "macos_hisec",
  "identity": {
    "hostname": "EDR-MAC29",
    "os_version": "macos14"
  },
  "macos": {
    "python_path": "/opt/homebrew/bin/python3",
    "root": "<REMOTE_REPO_ROOT>",
    "backend": "macos_accessibility",
    "launch_name": "com.edr-ga.target"
  }
}
```

## Auth Policy

This skill is designed for trusted intranet target automation. The local runtime
config is allowed to store target IPs, usernames, and passwords directly.

Prefer inline password auth:

```json
"auth": {"type": "password", "password": "<TARGET_PASSWORD>"}
```

All SSH command execution and file transfer goes through Paramiko. `password_env`
and key auth remain compatibility paths, but are not the default workflow. Do
not print real credentials in assistant responses, logs intended for sharing, or
docs committed to the repository. Keep real values in `~/.config/edr-gui-automation/targets.local.json`
or the file pointed to by `EDR_WD_CONFIG`, and make sure those files stay local.

Config mutations use an atomic replace, create a user-only `.bak`, and enforce
mode `0600` on POSIX. Preview target renames with `--dry-run`. Keep these
protections when extending config editing.

## Connect Modes

Use only these MCP connection modes:

- `direct`: agent connects directly to `ssh.host:mcp.port`.
- `local`: MCP server runs on the same machine as the agent; URL resolves to
  localhost.
- `tunnel`: agent uses an SSH tunnel and connects to `127.0.0.1:local_port`.

For `direct`, prepare the target host firewall before testing MCP. The default
MCP port is TCP `8765`; Windows targets need an inbound allow rule unless the
environment already allows it. For `tunnel`, the external firewall does not need
to expose `8765` because the agent connects to the local tunnel port.

Do not hard-code one mode in code paths. Let `TargetConfig.build_mcp_url()`
decide from the active target.

## Python Runtime Preconditions

The configured `windows.python_path` or `macos.python_path` must point to the
same Python runtime that will start `scripts/target/server.py`. Before deployment or
startup, verify that runtime can import the full target dependency set:

```bash
<REMOTE_PYTHON> -c 'import fastmcp, psutil, PIL; print("core deps ok")'
```

Windows GUI backend additionally requires:

```powershell
"<REMOTE_PYTHON>" -c "import pywinauto, pyautogui; print('windows gui deps ok')"
```

macOS GUI backend additionally requires:

```bash
'<REMOTE_PYTHON>' -c 'import pyautogui; print("mac gui deps ok")'
```

Do not treat a valid `python_path` string as sufficient. The interpreter must
exist, import all required packages, and have the platform GUI permissions
needed by the selected backend.

The runtime dependency source of truth is `pyproject.toml`. If pytest suites are
run from this checkout, also install `test_case/requirements_test.txt` on the
test runner and verify `pytest`/`httpx` imports there.

## Platform/Profile Safety

The application catalog's default is EDRClient on both platforms:

- `platform=windows` -> `windows_hisec`
- `platform=macos` -> `macos_hisec`

Omitting `app_profile` selects that platform's EDRClient profile. Setting it
explicitly always overrides the default; `macos_generic` remains available
as a non-product platform capability profile.

Set `app_profile` to any installed descriptor for that platform, for example
`windows_notepad` or `macos_calculator`; run `edr-ga products` to list choices
and `edr-ga config --validate` to check the selection. `edr-ga --target TARGET
open-app` uses the selected product, while `--profile ID` overrides it for one
call. For a new product, add an entry to the single reviewed catalog
`scripts/target/product_specs/apps.json` and deploy that tracked file to the target before
running; see [`scripts/target/product_specs/README.md`](../scripts/target/product_specs/README.md).

Do not silently run Windows HiSec tests against a macOS target. If a live backend
does not match the configured profile, fail clearly or route only through the
existing explicit profile-resolution logic.
