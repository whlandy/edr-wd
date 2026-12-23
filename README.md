# edr-gui-automation (edr-ga)

| Skill 能力 | 示例请求 | 输出 |
|---|---|---|
| EDR 端侧控制 | 打开测试机的 EDR 客户端，检查防护状态 | 验证结果和按需截图 |
| 操作流程固化 | 将刚录制的检查流程导出为 Python | 单个可编辑的 .py 文件 |

通过 `$edr-gui-automation` 或 `$edr-ga` 调用，详见 [Skill 使用说明](SKILL.md)。
在控制端从本分支安装运行库，并按[目标配置](references/target-config.md)配置设备。

```bash
python -m pip install .
edr-ga record export-python recordings/trajectories/TRJ-0001 --output check.py
python check.py --help
python check.py --target TARGET --config /path/to/targets.local.json
```

脚本内的 WORKFLOW 可直接审阅和编辑，运行时由受控执行器重新定位控件并验证断言。
脚本可以单独复制到已安装本版本运行库的机器。最后一条命令会操作实际设备。

## 发布目录

运行 `python scripts/build_skill.py /tmp/edr-gui-automation.zip` 生成发布包。
解压后在 Skill 根目录执行 `python -m pip install ./scripts`。
`scripts/core/` 是控制端代码，`scripts/target/` 是端侧代码，`SKILL.md` 包含元数据和操作指令，`examples/open_logs.py` 提供完整的回放示例。
私有配置请通过 `--config` 指定。开发文档集中在 `docs/`。

## Framework internals for maintainers

The following sections document the underlying framework and compatibility interfaces.

## Supported Profiles

| Profile | Target OS | Backend |
|---|---|---|
| `windows_hisec` | Windows | `windows_pywinauto` |
| `macos_hisec` | macOS | `macos_accessibility` |
| `macos_generic` | macOS | `macos_accessibility` |

The agent OS does not decide the GUI backend — the target OS and configured
profile do.

## Installation

Prerequisites:

- Python ≥ 3.9 (3.13+ recommended) on both agent and target machines.
- Windows targets: Python available on the interactive desktop session;
  pywinauto needs a real desktop, not a service session.
- macOS targets: Accessibility permission for the MCP server process.

Install on the agent machine:

```bash
pip install -e .
```

Deploy the target server (run from the agent machine; the scripts push and
register everything the target needs):

```bash
# Windows target
scripts/core/deploy.ps1

# macOS target
scripts/core/edr-ga.sh
```

## Configure

```bash
edr-ga config --init
# edit config/targets.local.json (never commit this file)
edr-ga config --validate
edr-ga config --list
```

Start from `config/targets.example.json`. Target names follow
`<IP 3rd octet>.<IP 4th octet>-<hostname>-<os-version>`, e.g.
`2.26-edr-win26-win11`. Remote targets use Paramiko with inline password auth
for trusted intranet use.

## Verify

```bash
edr-ga status                       # probe the configured target
edr-ga up                           # ensure the target MCP server runs
edr-ga tools                        # list exposed MCP tools
python3 -m pytest -q                # offline test gate
python test_case/run_tests.py --target <TARGET>   # profile-dispatched live suite
```

## Quick Start: Record And Replay

```bash
# 1. Record a flow on the target (locks the matching window first)
edr-ga --target <TARGET> record start \
  --name policy-flow --process-name EDRClient.exe --window-title '^EDRClient$'

# 2. Interact with the target application; add assertions as needed
edr-ga --target <TARGET> record assert

# 3. Stop and compile — writes recording.json, case.json, golden-trace.json,
#    generated pytest, and compile-report.json under recordings/<name>/
edr-ga --target <TARGET> record stop --output-root recordings

# 4. Check readiness (scroll/drag steps need a bound result verifier)
edr-ga --target <TARGET> replay recordings/policy-flow/golden-trace.json
```

A golden trace replays only when `status == "ready"` and every step is `ready`.
`incomplete` traces fail fast with `golden_trace_incomplete` — this is an
intentional safety gate, not a bug. See `references/recording.md` for the
readiness rules, assertion types, recovery behavior, and redaction guarantees.

For an interactive recorder panel on the target's own desktop (no LLM in the
loop):

```bash
edr-ga --target <TARGET> record ui      # agent-driven panel bridge
python3 scripts/open_recorder.py        # target-local double-click entry
```

## Documentation

### Local trajectory case memory (development branch)

`public` retains the committed baseline without case memory. On
`feat/trajectory-case-memory`, compilation registers local evidence and folder-based
v3 CLI replay links its persisted result. Search/compare never dispatch GUI inputs.
Use `edr-ga memory --record-root recordings search` and see
[`references/trajectory-memory.md`](references/trajectory-memory.md) for import,
rebuild, disable switch, and the explicit limits of this first version.

- `SKILL.md` — operating manual entry point with a task→reference table.
- `references/testing.md` — test suites, live gates, failure triage.
- `references/recording.md` — recording/replay end-to-end guide.
- `references/agent-workflow.md` — lifecycle and deployment internals.
- `docs/architecture/` — design documents: 03 record→replay, 09 cross-window
  sequence & instance binding, 10 compiler disambiguation, 11 basic-action
  usability & integrity (menu-layout locators, capture completeness C-rules),
  12 failure trajectory self-correction & agent re-record.
- `sops/INDEX.md` — fixed product verification procedures.

## Security Notes

- Never commit `config/targets.local.json`; it holds credentials.
- Recording captures, screenshots, OCR text, and evidence metadata are
  source-redacted on the target before persistence; password controls never
  yield readable assertion content (`recording_secret_plaintext` refusal).
- Replay evidence scrubs window titles and process names pre-persistence.
- See `SECURITY_NOTE.md` and `references/target-config.md` for the full model.

## Development

For the optional MAA projection tests, check out
[edr-cloud-recorder](https://github.com/whlandy/edr-cloud-recorder/tree/9b6728d7f67ed051c65bd981642c998779362a4f)
at revision `9b6728d7f67ed051c65bd981642c998779362a4f` in the sibling
directory or set `EDR_RECORDER_HOME` to its root. The Windows native hotkey
smoke test requires Windows. Use `python3 -m pytest -q -m regression` to
run only the regression matrices.

```bash
pip install -e ".[test]"
python3 -m pytest -q                                  # fast offline gate
python3 -m pytest -q -m "unit or regression"          # full offline gate
python3 -m pytest -q -m integration                   # needs a live target
```

Status markers: `unit` (deterministic offline), `regression` (exhaustive
offline matrices), `integration` (configured live MCP target), `e2e`
(live GUI). Live recording acceptance is opt-in via
`EDR_WD_RECORDING_E2E=1` — passing offline fakes never substitutes for the
live gate.

## License And Scope

Internal automation tooling for authorized HiSecEndpoint / EDRClient test
environments. Use only against targets you are authorized to automate.
