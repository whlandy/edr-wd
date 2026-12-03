"""
mcp_manager.py — edr-gui-automation MCP Server lifecycle management from the agent side.

Responsibilities (Phase 3):
  - Receive a target name or pre-resolved target config
  - Build the MCP URL via target_manager's _build_mcp_url helper
  - Perform MCP initialize (Streamable HTTP + SSE)
  - Return structured result with session_id

Not responsible for:
  - SSH / server start / Task Scheduler (delegated to target_manager)
  - Config loading (delegated to TargetConfig)

Architecture:
  target_manager.ensure_server_running()  →  TCP port open (tcp_only)
  mcp_manager.initialize(target_name)     →  MCP session ready

Normal callers should use ``TargetSubAgent.ensure_ready()``, ``tools_list()``,
and ``call_tool()`` for session ownership and normalized results. The lower-level
functions in this module remain available for transport diagnostics.
"""

from __future__ import annotations

import json
import http.client
import re
import socket
import urllib.parse
import urllib.request
import urllib.error
from typing import Optional

# Re-export for backward compatibility with existing callers
from .target_config import TargetConfig

# ── Constants ──────────────────────────────────────────────────────────────────

MCP_INIT_TIMEOUT = 10.0   # seconds to wait for MCP initialize response
MCP_PROTOCOL_VERSION = "2025-03-26"  # confirmed working with the server


# ── Low-level MCP HTTP ────────────────────────────────────────────────────────

def _mcp_initialize(url: str, timeout: float = MCP_INIT_TIMEOUT) -> tuple[bool, Optional[str], Optional[str]]:
    """
    Send MCP initialize via Streamable HTTP POST.

    Server (FastMCP 3.x) responds with:
      - HTTP 200 + text/event-stream body containing JSON-RPC result
      - Mcp-Session-Id header for subsequent requests

    Returns (ok, session_id, error_msg).
    """
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "edr-ga-agent", "version": "1.0"},
        },
    }).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }

    try:
        status, resp_headers, raw = _post_sse(url, payload, headers, timeout=timeout)
        session = resp_headers.get("mcp-session-id") or resp_headers.get("Mcp-Session-Id")

        if session:
            return (True, session, None)
        if status == 200:
            # Server responded without session header — still OK if we got JSON
            # Try to extract session from SSE body
            session_in_body = _extract_session_from_sse(raw)
            if session_in_body:
                return (True, session_in_body, None)
            return (True, None, None)
        return (False, None, f"status={status}")

    except _HTTPStatusError as e:
        session = e.headers.get("mcp-session-id") or e.headers.get("Mcp-Session-Id")
        if session:
            return (True, session, f"HTTP {e.status}: {e.body[:200]}")
        return (False, None, f"HTTP {e.status}: {e.body[:200]}")

    except (urllib.error.URLError, socket.timeout, OSError, http.client.HTTPException) as e:
        return (False, None, f"{type(e).__name__}: {e}")


def _extract_session_from_sse(raw: str) -> Optional[str]:
    """Extract JSON-RPC result from SSE-encoded body, return session if present."""
    # Format: "event: message\\r\\ndata: {...}\\r\\n\\r\\n"
    for line in raw.split("\r\n"):
        if line.startswith("data:"):
            try:
                data = json.loads(line[5:].strip())
                result = data.get("result", {})
                if isinstance(result, dict) and "protocolVersion" in result:
                    return data.get("id")  # session is in the session header, not body
            except (json.JSONDecodeError, ValueError):
                pass
    return None


# ── Public API ────────────────────────────────────────────────────────────────

def initialize(name: Optional[str] = None, *, repair_tunnel: bool = True) -> dict:
    """
    Initialize MCP session with the target server.

    Takes an optional target name (uses default if None), resolves its config,
    builds the MCP URL, and performs the MCP initialize handshake.

    Returns {
        "ok": True,
        "target": str,
        "stage": "mcp_initialize",
        "data": {
            "session_id": str,
            "mcp_url": str,
            "protocol_version": str,
            "server_info": {...},
            "ready_level": "mcp_ready",
        }
    }

    Raises SSHAuthError / UnsupportedAuthType on config errors (not caught here).
    """
    tc = TargetConfig()
    target_name = name or _get_default_target_name(tc)
    _validate_name_or_raise(target_name, tc)

    # Build MCP URL directly — no SSH auth resolution needed
    mcp_url = tc.build_mcp_url(target_name)

    ok, session, error = _mcp_initialize(mcp_url)
    tunnel_repaired = False
    tunnel_error = None
    cfg = tc.get_target(target_name)
    if (
        not ok
        and repair_tunnel
        and cfg.get("mcp", {}).get("connect_mode") == "tunnel"
    ):
        # A Paramiko forwarding process may keep its local listener after the
        # underlying SSH transport has died. Replace that owned stale process
        # once and retry MCP initialization; never touch an unowned port.
        from .tunnel import ensure_tunnel

        tunnel_result = ensure_tunnel(target_name)
        if tunnel_result.get("ok"):
            ok, session, error = _mcp_initialize(mcp_url)
            tunnel_repaired = tunnel_result.get("status") == "started"
        else:
            tunnel_error = tunnel_result.get("error")

    if ok:
        return {
            "ok": True,
            "target": target_name,
            "stage": "mcp_initialize",
            "data": {
                "session_id": session,
                "mcp_url": mcp_url,
                "protocol_version": MCP_PROTOCOL_VERSION,
                "ready_level": "mcp_ready",
                "tunnel_repaired": tunnel_repaired,
            },
        }
    else:
        return {
            "ok": False,
            "target": target_name,
            "stage": "mcp_initialize",
            "error": f"MCP initialize failed: {error}",
            "mcp_url": mcp_url,
            "tunnel_error": tunnel_error,
        }


def get_mcp_tools(session_id: str, mcp_url: Optional[str] = None) -> dict:
    """
    Call MCP tools/list to retrieve available tools.
    Requires session_id from initialize() and the same mcp_url.
    """
    if not mcp_url:
        return {"ok": False, "error": "mcp_url required"}
    return _mcp_jsonrpc(session_id, mcp_url, "tools/list", {})


def call_mcp_tool(session_id: str, mcp_url: str, tool_name: str,
                  arguments: Optional[dict] = None, timeout: Optional[float] = None) -> dict:
    """
    Call an MCP tool by name with optional arguments and per-call timeout.

    Args:
        session_id: MCP session ID from initialize()
        mcp_url: MCP server URL
        tool_name: name of the tool to call
        arguments: tool arguments dict
        timeout: per-call timeout in seconds (overrides MCP_INIT_TIMEOUT for this call only)
    """
    return _mcp_jsonrpc(session_id, mcp_url, "tools/call", {
        "name": tool_name,
        "arguments": arguments or {},
    }, timeout=timeout)


def unwrap_tool_result(result: dict) -> dict:
    """Return a tool's JSON payload without the JSON-RPC/FastMCP envelopes."""
    if not isinstance(result, dict):
        return {"ok": False, "raw": result}
    if not result.get("ok") or "data" not in result:
        return result
    data = result.get("data", {})
    result_obj = data.get("result", data) if isinstance(data, dict) else data
    if isinstance(result_obj, dict) and "content" in result_obj:
        for block in result_obj.get("content", []):
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                try:
                    parsed = json.loads(text)
                    return parsed if isinstance(parsed, dict) else {"ok": True, "data": parsed}
                except (TypeError, json.JSONDecodeError):
                    return {"ok": False, "raw": text}
    return result_obj if isinstance(result_obj, dict) else {"ok": True, "data": result_obj}


def unwrap_tools_list(result: dict) -> dict:
    """Normalize ``tools/list`` to ``{ok, tools}`` for callers and CLIs."""
    if not isinstance(result, dict) or not result.get("ok"):
        return result if isinstance(result, dict) else {"ok": False, "raw": result}
    data = result.get("data", {})
    result_obj = data.get("result", data) if isinstance(data, dict) else {}
    tools = result_obj.get("tools") if isinstance(result_obj, dict) else None
    if not isinstance(tools, list):
        return {"ok": False, "error": "MCP tools/list response did not contain a tools list"}
    return {"ok": True, "tools": tools}


_jsonrpc_id_counter = 1


def _next_rpc_id() -> int:
    global _jsonrpc_id_counter
    cur = _jsonrpc_id_counter
    _jsonrpc_id_counter += 1
    return cur


def _mcp_jsonrpc(session_id: str, mcp_url: str, method: str, params: dict,
                 timeout: Optional[float] = None) -> dict:
    """Send a JSON-RPC request with an active MCP session."""
    rpc_id = _next_rpc_id()
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": method,
        "params": params,
    }).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Mcp-Session-Id": session_id,
    }

    effective_timeout = timeout if timeout is not None else MCP_INIT_TIMEOUT

    try:
        _status, _headers, raw = _post_sse(
            mcp_url, payload, headers, timeout=effective_timeout,
        )
        return _parse_sse_response(raw, expected_id=rpc_id)
    except socket.timeout:
        return {"ok": False, "error": f"socket timeout after {effective_timeout}s waiting for JSON-RPC response"}
    except _HTTPStatusError as e:
        return {"ok": False, "error": f"HTTP {e.status}: {e.body[:200]}"}
    except (urllib.error.URLError, socket.timeout, OSError, http.client.HTTPException) as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _parse_sse_response(raw: str, expected_id: Optional[int] = None) -> dict:
    """
    Parse SSE-encoded JSON-RPC response into a clean dict.

    SSE format (FastMCP 3.x):
      : comment / ping lines         → skip
      event: <event_type>           → skip (we only care about data:)
      data: <JSON>                  → parse as JSON-RPC
      (blank lines)                  → skip

    If raw contains no parseable data at all, returns error indicating raw content.
    If expected_id is provided, only returns a data: line whose JSON-RPC id matches.
    """
    data_lines = []
    for line in raw.split("\r\n"):
        stripped = line.strip()
        # Skip blank lines and SSE comment/ping lines (start with :)
        if not stripped or stripped.startswith(":"):
            continue
        # Skip SSE event metadata lines
        if stripped.startswith("event:"):
            continue
        # Collect data: lines (support multi-line JSON)
        if stripped.startswith("data:"):
            data_lines.append(stripped[5:].strip())

    if not data_lines:
        # No data: lines found — return the raw content for debugging
        sample = raw.split("\r\n")[0][:100] if raw else "(empty)"
        return {"ok": False, "error": f"no SSE data: found. raw: {sample}"}

    # Parse data lines in reverse order (last event wins in SSE)
    for data_str in reversed(data_lines):
        try:
            data = json.loads(data_str)
            # If we have an expected id, only return matching responses
            if expected_id is not None:
                rpc_id = data.get("id")
                if rpc_id != expected_id:
                    continue
            return {"ok": True, "data": data}
        except (json.JSONDecodeError, ValueError):
            continue

    return {"ok": False, "error": "SSE data: lines found but none were valid JSON"}


class _HTTPStatusError(Exception):
    def __init__(self, status: int, headers: dict[str, str], body: str):
        self.status = status
        self.headers = headers
        self.body = body
        super().__init__(f"HTTP {status}: {body[:200]}")


def _post_sse(url: str, payload: bytes, headers: dict[str, str], timeout: float) -> tuple[int, dict[str, str], str]:
    """POST JSON-RPC and read one SSE event without waiting for stream EOF."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http":
        raise urllib.error.URLError(f"unsupported MCP URL scheme: {parsed.scheme}")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
    try:
        conn.request("POST", path, body=payload, headers=headers)
        resp = conn.getresponse()
        resp_headers = {k: v for k, v in resp.getheaders()}
        raw = _read_all_sse_data(resp)
        if resp.status >= 400:
            raise _HTTPStatusError(resp.status, resp_headers, raw)
        return resp.status, resp_headers, raw
    finally:
        conn.close()


def _read_all_sse_data(resp) -> str:
    """
    Read one complete SSE event from a Streamable HTTP response.

    FastMCP keeps the HTTP connection open for streaming, so waiting for EOF can
    hang until the socket timeout even though the JSON-RPC response has already
    arrived.  A blank line terminates one SSE event; once we have seen a data:
    line and then the event terminator, return immediately.
    """
    lines: list[bytes] = []
    saw_data = False
    while True:
        line = resp.readline()
        if not line:
            break
        lines.append(line)
        if line.lstrip().startswith(b"data:"):
            saw_data = True
        if saw_data and line.strip() == b"":
            break
    return b"".join(lines).decode("utf-8", errors="replace")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _get_default_target_name(tc_or_targets: Optional[TargetConfig | dict] = None) -> str:
    """Get default target name. Pass a TargetConfig instance or a targets dict."""
    if tc_or_targets is None:
        tc = TargetConfig()
    elif isinstance(tc_or_targets, TargetConfig):
        tc = tc_or_targets
    else:
        default = tc_or_targets.get("default_target")
        if not default:
            raise ValueError("No default target set")
        return default
    default = tc.get_default_target()
    if not default:
        raise ValueError("No default target set in config/targets.local.json")
    return default


def _validate_name_or_raise(name: str, tc_or_targets: Optional[TargetConfig | dict] = None) -> None:
    """Validate target name exists. Pass a TargetConfig instance or a targets dict."""
    if tc_or_targets is None:
        tc = TargetConfig()
    elif isinstance(tc_or_targets, TargetConfig):
        tc = tc_or_targets
    else:
        if name not in tc_or_targets:
            raise ValueError(f"Unknown target: {name}. Available: {list(tc_or_targets.keys())}")
        return
    if not tc.has_target(name):
        raise ValueError(f"Unknown target: {name}. Available: {list(tc.list_targets().keys())}")


# ── GUI readiness check ─────────────────────────────────────────────────────────

def health_detail(target_name: Optional[str] = None) -> dict:
    """
    Perform a full MCP health check: initialize + status + list_windows.

    This is the single entry point for GUI-readiness detection. It uses the
    existing MCP session management (SSE, Mcp-Session-Id) via initialize()
    and call_mcp_tool(), so SSE/MCP protocol is handled correctly.

    Returns:
        {"ok": True,  "ready_level": "gui_ready",  "backend": "...", "list_windows_count": N}
        {"ok": True,  "ready_level": "tcp_only",    "backend": None, "list_windows_count": 0}
        {"ok": False, "ready_level": "unreachable", "error": "..."}
    """
    tc = TargetConfig()
    name = target_name or _get_default_target_name(tc)
    _validate_name_or_raise(name, tc)

    mcp_url = tc.build_mcp_url(name)

    # Step 1: initialize MCP session
    init_result = initialize(name)
    if not init_result.get("ok"):
        return {
            "ok": False,
            "ready_level": "unreachable",
            "error": init_result.get("error", "initialize failed"),
            "mcp_url": mcp_url,
        }

    session_id = init_result["data"]["session_id"]
    # mcp_url is reconstructed from config to avoid storing it in session state
    mcp_url = init_result["data"]["mcp_url"]

    # Step 2: call status tool → extract backend
    backend = None
    status_result = call_mcp_tool(session_id, mcp_url, "status", {}, timeout=5.0)
    if status_result.get("ok"):
        # FastMCP wraps tool results in {data: {result: {content: [...]}}}
        # where result.content[0].text is the tool's JSON return value.
        d = status_result.get("data", {})
        result_obj = d.get("result", d)
        for block in result_obj.get("content", []):
            if block.get("type") == "text":
                try:
                    data = json.loads(block["text"])
                    backend = data.get("backend")
                except (json.JSONDecodeError, ValueError):
                    pass

    # Step 3: call list_windows tool → count windows
    window_count = 0
    lw_result = call_mcp_tool(session_id, mcp_url, "list_windows", {}, timeout=5.0)
    if lw_result.get("ok"):
        # Navigate through FastMCP envelope: data → result → content blocks
        d = lw_result.get("data", {})
        result_obj = d.get("result", d)
        for block in result_obj.get("content", []):
            if block.get("type") == "text":
                try:
                    data = json.loads(block["text"])
                    window_count = len(data.get("windows", []))
                except (json.JSONDecodeError, ValueError):
                    pass

    gui_ready = window_count > 0
    # gui_ready only means the backend can enumerate at least one window.
    # It does NOT mean HiSec/EDR is ready for automation — that requires
    # profile-level checks (e.g. "华为HiSec" window present for windows_hisec).
    ready_level = "gui_ready" if gui_ready else "tcp_only"

    return {
        "ok": True,
        "ready_level": ready_level,
        "server_gui_ready": gui_ready,
        # DEPRECATED alias — remove after all callers are updated
        "gui_ready": gui_ready,
        # "profile_ready" is not checked here — caller must do profile-specific validation
        "backend": backend,
        "list_windows_count": window_count,
        # NOTE: session_id is intentionally omitted — caller should not cache or
        # reuse MCP sessions; each call to health_detail() initializes fresh.
    }
