"""Regression tests for Stage 3: MCP tool bridging, publicToolName, and real tools/call execution."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from dsh.mcp import MAX_PUBLIC_NAME_LENGTH, public_tool_name
from dsh.server.state import build_state

_STDIO_MCP_SERVER_SCRIPT = """
import json, sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "demo-stdio", "version": "1.0.0"},
            },
        }
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "tools": [
                    {
                        "name": "add.numbers",
                        "description": "Add two integers",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "a": {"type": "integer"},
                                "b": {"type": "integer"},
                            },
                            "required": ["a", "b"],
                        },
                    },
                    {
                        "name": "boom",
                        "description": "Always returns an MCP tool error",
                        "inputSchema": {"type": "object", "properties": {}},
                    },
                ]
            },
        }
    elif method == "tools/call":
        params = req.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "add.numbers":
            total = int(args["a"]) + int(args["b"])
            resp = {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [{"type": "text", "text": f"sum={total}"}],
                },
            }
        elif name == "boom":
            resp = {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "remote failure occurred"}],
                },
            }
        else:
            resp = {
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32601, "message": f"unknown tool {name}"},
            }
    else:
        continue
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
"""


def test_public_tool_name_parity() -> None:
    assert public_tool_name("docs", "search") == "mcp__docs__search"

    # Non-alphanumeric char triggers lossy normalization + 12-hex sha256 suffix
    normalized = public_tool_name("docs", "add.numbers")
    assert normalized.startswith("mcp__docs__add_numbers_")
    assert len(normalized) <= MAX_PUBLIC_NAME_LENGTH
    assert normalized == public_tool_name("docs", "add.numbers")

    # Distinct identities with same normalized prefix never collide
    a = public_tool_name("docs", "a.b")
    b = public_tool_name("docs", "a/b")
    assert a != b

    # Long name is truncated to <= 64 chars with 12-hex hash
    long_name = public_tool_name("very_long_server_namespace", "extremely_long_remote_tool_name_exceeding_limit")
    assert len(long_name) == MAX_PUBLIC_NAME_LENGTH


@pytest.mark.asyncio
async def test_mcp_stdio_bridge_discovers_registers_calls_and_unregisters(tmp_path: Path) -> None:
    script_path = tmp_path / "mock_mcp_server.py"
    script_path.write_text(_STDIO_MCP_SERVER_SCRIPT, encoding="utf-8")

    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"

    cfg = state.mcp.upsert_server(
        {
            "id": "demo_srv",
            "name": "demo",
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(script_path)],
            "enabled": True,
        }
    )

    probe = await state.mcp.test_connection(cfg.id, timeout_s=10.0)
    assert probe["ok"] is True
    assert len(probe["tools"]) == 2

    synced = state.mcp.sync_tools_into(state.registry, server_id=cfg.id)
    add_pub = public_tool_name("demo", "add.numbers")
    boom_pub = public_tool_name("demo", "boom")
    assert set(synced[cfg.id]) == {add_pub, boom_pub}
    assert state.registry.resolve(add_pub) is not None
    assert state.registry.resolve(boom_pub) is not None

    # Standard session sees MCP tools; minimal preset hides them
    std_sess = state.create_session(cwd=str(tmp_path), provider="mock", model="mock-echo")
    min_sess = state.create_session(cwd=str(tmp_path), provider="mock", model="mock-echo", agent_preset="minimal")
    std_tool_names = {s.name for s in state.agent_for(std_sess.id)._effective_schemas()}
    min_tool_names = {s.name for s in state.agent_for(min_sess.id)._effective_schemas()}
    assert add_pub in std_tool_names
    assert add_pub not in min_tool_names

    # Execute bridged tool through pipeline -> raw name "add.numbers" sent via tools/call
    res = await state.pipeline.execute(
        call_id="mcp_call_1",
        name=add_pub,
        arguments=json.dumps({"a": 3, "b": 4}),
        session_id=std_sess.id,
        cwd=str(tmp_path),
    )
    assert res.isError is False
    assert res.content[0].text == "sum=7"

    # Remote isError=true propagates as structured tool failure
    err_res = await state.pipeline.execute(
        call_id="mcp_call_2",
        name=boom_pub,
        arguments="{}",
        session_id=std_sess.id,
        cwd=str(tmp_path),
    )
    assert err_res.isError is True
    assert "remote failure occurred" in err_res.content[0].text

    # Unregistering / deleting removes tools from ToolRegistry
    state.mcp.unregister_server_tools(cfg.id)
    state.mcp.delete_server(cfg.id)
    assert state.registry.resolve(add_pub) is None
    await state.close_async()
    assert state.registry.resolve(boom_pub) is None
