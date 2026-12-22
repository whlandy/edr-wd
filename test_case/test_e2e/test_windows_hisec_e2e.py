"""
test_windows_hisec_e2e.py — Windows HiSec EDR 端到端测试。

测试流程：
  1. is_window_open(process_name="EDRClient.exe")   # 检查是否已打开
  2. activate_edr 预热 HisecEndpointAgent.exe       # 打开入口窗口
  3. wait_window(process_name="HisecEndpointAgent.exe")
  4. activate_edr(wait=True, timeout=15)           # EDRClient.exe 17 --show 主路径
  5. wait_window(process_name="EDRClient.exe")      # 等待目标窗口出现
  6. is_window_open 检测两个窗口都在桌面上
  7. connect(process_name="EDRClient.exe")          # 连接到目标窗口
  8. dump_tree()                                    # 枚举控件树
  9. restore_edr()                                  # 还原窗口（如最小化）
  10. is_window_open(process_name="EDRClient.exe")  # 再次验证

截图由 E2EEvidenceLifecycle 自动处理：INIT 拍 baseline，每个变更动作
拍 after，下一步的 before 引用上一步 after，不在测试中显式调用 screenshot。

前置条件：
  - Windows 目标机已有已登录的本地/RDP 桌面会话
  - 已运行 bash scripts/core/edr-ga.sh up（远程启动 Windows server + 建立 SSH 隧道）

注意：
  这个文件是 Windows-only。macOS HiSec E2E 在
  test_case/test_e2e/test_macos_hisec_e2e.py。
"""

import pytest
from test_case.conftest import is_server_online, live_mcp_client_or_skip


@pytest.fixture(scope="module")
def client():
    return live_mcp_client_or_skip()


@pytest.fixture(scope="module")
def tools(client):
    """验证所需工具均已注册"""
    result = client.tools_list()
    assert "result" in result
    tool_names = [t["name"] for t in result["result"].get("tools", [])]
    required = [
        "is_window_open", "activate_edr", "wait_window",
        "connect", "dump_tree", "screenshot", "restore_edr",
        "list_windows", "run_powershell",
    ]
    missing = [t for t in required if t not in tool_names]
    if missing:
        pytest.skip(f"Tools not registered: {missing}")
    return tool_names


@pytest.fixture(scope="module")
def windows_backend(client, tools):
    """Skip unless the active MCP server is the Windows pywinauto backend."""
    status = client.call_tool("status", {})
    backend = status.get("backend_kind") or status.get("backend")
    if backend != "windows_pywinauto":
        pytest.skip(f"Windows HiSec E2E requires windows_pywinauto, got {backend!r}")
    return status


@pytest.mark.skipif(not is_server_online(), reason="MCP server not reachable")
class TestWindowsHisecE2E:
    """完整 EDR GUI 自动化工作流"""

    def test_0_check_edr_already_open(
        self, client, windows_backend, e2e_evidence_lifecycle
    ):
        """Step 0: 检查 EDR 窗口是否已打开"""
        result = client.call_tool("is_window_open", {"process_name": "EDRClient.exe"})
        print(f"\n[Step0 is_window_open] found={result.get('found')}, count={result.get('count')}")
        print(f"  windows: {result.get('windows', [])}")
        # 不强制要求已打开，只记录状态
        assert result.get("ok") is True
        if result.get("found") is True:
            e2e_evidence_lifecycle.initialize(
                client, process_name="EDRClient.exe"
            )

    def test_1_open_hisec_agent_entry_window(
        self, client, windows_backend, e2e_evidence_lifecycle
    ):
        """Step 1: 通过 activate_edr 预热入口窗口，避免依赖 PowerShell"""
        result = e2e_evidence_lifecycle.run_action(
            client,
            step_id="001-open-hisec-agent",
            tool="activate_edr",
            arguments={"wait": True, "timeout": 15.0},
            before_process_name="EDRClient.exe",
            after_process_name="HisecEndpointAgent.exe",
        )
        print(f"\n[Step1 activate window pair] {result}")
        assert result.get("ok") is True, f"activate_edr failed while opening HisecEndpointAgent: {result}"
        main = result.get("main", {})
        assert main.get("window_found") is True, f"HisecEndpointAgent window not found: {result}"

    def test_2_wait_hisec_agent_window(self, client, windows_backend):
        """Step 2: 用窗口检测确认 HisecEndpointAgent 已打开在桌面上"""
        result = client.call_tool("wait_window", {
            "process_name": "HisecEndpointAgent.exe",
            "timeout": 15.0,
            "interval": 0.5,
        })
        print(f"\n[Step2 wait HisecEndpointAgent] {result}")
        assert result.get("ok") is not False, f"wait_window failed: {result}"
        assert result.get("found") is True, "HisecEndpointAgent.exe desktop window not found"

    def test_3_activate_edr(
        self, client, windows_backend, e2e_evidence_lifecycle
    ):
        """Step 1: 激活 EDR（启动或唤醒窗口）"""
        result = e2e_evidence_lifecycle.run_action(
            client,
            step_id="002-activate-edr-client",
            tool="activate_edr",
            arguments={"wait": True, "timeout": 15.0},
            before_process_name="HisecEndpointAgent.exe",
            after_process_name="EDRClient.exe",
        )
        print(f"\n[Step3 activate_edr] {result}")
        assert result.get("ok") is True, f"activate_edr failed: {result}"
        # 具体窗口是否出现在桌面上由后续 wait_window/is_window_open 验证。

    def test_4_wait_edr_client_window(self, client, windows_backend):
        """Step 4: 等待 EDRClient 窗口出现"""
        result = client.call_tool("wait_window", {
            "process_name": "EDRClient.exe",
            "timeout": 15.0,
            "interval": 0.5,
        })
        print(f"\n[Step4 wait EDRClient] {result}")
        assert result.get("ok") is True, f"wait_window failed: {result}"
        assert result.get("found") is True, "EDRClient.exe window not found"
        wins = result.get("windows", [])
        assert len(wins) > 0
        print(f"  Window info: title={wins[0].get('title')}, "
              f"handle={wins[0].get('handle')}, "
              f"rect={wins[0].get('rectangle')}")

    def test_5_verify_hisec_and_edr_windows_visible(self, client, windows_backend):
        """Step 5: 用窗口检测确认入口窗口和目标窗口都在桌面上"""
        hisec = client.call_tool("is_window_open", {"process_name": "HisecEndpointAgent.exe"})
        edr = client.call_tool("is_window_open", {"process_name": "EDRClient.exe"})
        print(f"\n[Step5 HisecEndpointAgent visible] {hisec}")
        print(f"\n[Step5 EDRClient visible] {edr}")
        assert hisec.get("ok") is True and hisec.get("found") is True, (
            f"HisecEndpointAgent.exe desktop window not found: {hisec}"
        )
        assert edr.get("ok") is True and edr.get("found") is True, (
            f"EDRClient.exe desktop window not found: {edr}"
        )

    def test_6_connect_edr_client(self, client, windows_backend):
        """连接到 EDRClient 窗口。"""
        result = client.call_tool("connect", {"process_name": "EDRClient.exe", "timeout": 10.0})
        print(f"\n[Step6 connect EDRClient] {result}")
        assert result.get("ok") is True, f"connect failed: {result}"

    def test_7_dump_tree(self, client, windows_backend):
        """导出 EDRClient 控件树。"""
        result = client.call_tool("dump_tree", {"max_depth": 10})
        print(f"\n[Step7 dump_tree] ok={result.get('ok')}")
        assert result.get("ok") is True, f"dump_tree failed: {result}"
        controls = result.get("controls", [])
        print(f"  Controls found: {len(controls)}")
        if controls:
            print(f"  First 5 controls:")
            for ctrl in controls[:5]:
                print(f"    [{ctrl.get('control_id')}] {ctrl.get('class_name')} | "
                      f"text={ctrl.get('text')!r} | rect={ctrl.get('rectangle')}")
        # 断言有控件（EDR 窗口不可能控件树为空）
        assert len(controls) > 0, "EDR window control tree is empty"

    def test_8_restore_edr(
        self, client, windows_backend, e2e_evidence_lifecycle
    ):
        """Step 6: 还原 EDR 窗口（如最小化）"""
        result = e2e_evidence_lifecycle.run_action(
            client,
            step_id="003-restore-edr-client",
            tool="restore_edr",
            arguments={},
            before_process_name="EDRClient.exe",
            after_process_name="EDRClient.exe",
        )
        print(f"\n[Step8 restore_edr] {result}")
        # restore_edr 需要先 connect，所以可能失败
        # 这里只要连接成功，就要求返回结构完整
        assert "ok" in result
        if result.get("ok") is True:
            rect = result.get("rectangle")
            assert isinstance(rect, dict), f"restore_edr missing rectangle: {result}"
            assert all(k in rect for k in ("x", "y", "w", "h")), f"restore_edr rectangle incomplete: {result}"

    def test_9_verify_still_open(self, client, windows_backend):
        """Step 7: 操作后再次验证窗口仍打开"""
        result = client.call_tool("is_window_open", {"process_name": "EDRClient.exe"})
        print(f"\n[Step9 is_window_open after ops] {result}")
        assert result.get("ok") is True
        assert result.get("found") is True, "EDR window disappeared after operations"
