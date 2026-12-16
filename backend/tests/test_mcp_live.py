import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from dsh.contracts import HarnessError
from dsh.server.state import build_state
from test_browser_use import context

pytestmark = pytest.mark.asyncio


async def until(predicate):
    async with asyncio.timeout(6):
        while not predicate():
            await asyncio.sleep(.025)


async def launch(host, root, **kwargs):
    cfg = host.mcp.upsert_server(dict(id="lab", name="lab", command=sys.executable,
                                     args=[str(Path(__file__).with_name("mcp_fixture.py")), str(root)],
                                     **kwargs))
    await host.mcp.start()
    return cfg


async def test_live_stdio_refresh_and_no_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("HOST_ONLY_SECRET", "secret")
    host = build_state(tmp_path / "home")
    ctx = context(host)
    resolve = host.registry.resolve
    try:
        cfg = await launch(host, tmp_path, reconnect=dict(initialDelayMs=50))
        assert cfg.status == "connected", cfg.lastError
        status = resolve("mcp__lab__status")
        for _ in range(2):
            result = await status.execute({}, ctx)
            assert result["content"][0]["text"] == "G1 recorded=0 host_secret=False"
        args = {"server": "lab"}
        resources = resolve("list_mcp_resources")
        first = await resources.execute(args, ctx)
        second = await resources.execute(dict(args, cursor=first["nextCursor"]), ctx)
        assert second["resources"][0]["uri"] == "lab://report"
        templates = await resolve("list_mcp_resource_templates").execute(args, ctx)
        assert templates["resourceTemplates"][0]["uriTemplate"] == "lab://meter/{id}"
        read = resolve("read_mcp_resource")
        value = await read.execute(dict(args, uri="lab://meter"), ctx)
        assert value["contents"][1]["blob"] not in read.render(args, value)[0].text
        assert (tmp_path / "starts").read_text() == "1"
        with pytest.raises(HarnessError, match="Outcome unknown"):
            await resolve("mcp__lab__record").execute({}, ctx)
        prompt = lambda: "\n".join(host.mcp.prompt(ctx.session))
        await until(lambda: "LARK2" in prompt())
        assert "LARK1" not in prompt() and prompt().count("LARK2") == 1
        assert (tmp_path / "recorded").read_text().splitlines() == ["recorded"]
        (tmp_path / "change").touch()
        await resolve("mcp__lab__status").execute({}, ctx)
        await until(lambda: resolve("mcp__lab__refreshed"))
        assert not resolve("mcp__lab__status")
        proc = host.mcp.links["lab"].wire.proc
        host.mcp.upsert_server(dict(id="lab", enabled=False))
        await host.mcp.drain("lab")
        assert proc.returncode is not None and not prompt()
        assert not resolve("mcp__lab__refreshed")
        with pytest.raises(HarnessError):
            await status.execute({}, ctx)
    finally:
        await host.close_async()


async def test_scoped_loading(tmp_path):
    host = build_state(tmp_path / "home")
    one, two, denied = [context(host) for _ in range(3)]
    mgr = host.mcp
    try:
        await launch(host, tmp_path, toolLoading="on-demand", sessionIds=[one.session_id, two.session_id])
        name = "mcp__lab__status"
        tool = host.registry.resolve(name)
        loader = host.registry.resolve("mcp__lab__load_tools")
        assert not mgr.prompt(denied.session)
        assert "More details" not in str(mgr.prompt(one.session))
        assert not mgr.allowed(name, one.session)
        with pytest.raises(HarnessError):
            await tool.execute({}, one)
        with pytest.raises(HarnessError):
            await loader.execute({"tools": ["status"]}, denied)
        with pytest.raises(HarnessError):
            await host.registry.resolve("list_mcp_resources").execute({"server": "lab"}, denied)
        await loader.execute({"tools": ["status"]}, one)
        assert mgr.allowed(name, one.session) and not mgr.allowed(name, two.session)
        assert await tool.execute({}, one)
    finally:
        await host.close_async()

@pytest.mark.parametrize("failure", [404, 503])
async def test_http_expired_session_vs_unknown_outcome(tmp_path, monkeypatch, failure):
    host = build_state(tmp_path)
    ctx = context(host)
    calls, deleted, sessions = [], [], []

    def serve(req):
        assert req.headers["Authorization"] == "Bearer dummy"
        if req.method == "DELETE":
            deleted.append(req.headers["Mcp-Session-Id"])
            return httpx.Response(204)
        msg = json.loads(req.content)
        method = msg["method"]
        headers = {}
        if method == "initialize":
            sessions.append(f"s{len(sessions) + 1}")
            headers["Mcp-Session-Id"] = sessions[-1]
            result = dict(capabilities=dict(tools={}), instructions="Active " + sessions[-1])
        else:
            assert req.headers["Mcp-Session-Id"] == sessions[-1]
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                result = dict(tools=[dict(name="echo", inputSchema={"type": "object"})])
            else:
                assert method == "tools/call"
                calls.append(sessions[-1])
                if len(calls) == 1:
                    return httpx.Response(failure)
                result = dict(content=[dict(type="text", text="hello")])
                frame = dict(jsonrpc="2.0", id=msg["id"], result=result)
                return httpx.Response(200, text="data: " + json.dumps(frame) + "\n\n",
                                      headers={"Content-Type": "text/event-stream"})
        return httpx.Response(200, json=dict(id=msg["id"], jsonrpc="2.0", result=result), headers=headers)

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve), **kw))
    try:
        cfg = await launch(host, tmp_path, transport="streamable-http", url="https://lab.invalid/mcp",
                           headers={"Authorization": "Bearer dummy"}, reconnect=dict(initialDelayMs=20))
        assert cfg.status == "connected", cfg.lastError
        assert "dummy" not in str(cfg.to_dict())
        assert await host.registry.resolve("list_mcp_resources").execute({"server": "lab"}, ctx) == {"resources": []}
        tool = host.registry.resolve("mcp__lab__echo")
        if failure == 404:
            assert (await tool.execute({}, ctx))["content"][0]["text"] == "hello"
            assert calls == ["s1", "s2"]
        else:
            with pytest.raises(HarnessError):
                await tool.execute({}, ctx)
            await until(lambda: "Active s2" in str(host.mcp.prompt(ctx.session)))
            assert calls == ["s1"]
        host.mcp.upsert_server({"id": "lab", "url": "https://different.invalid"})
        await host.mcp.drain("lab")
        assert not host.mcp.get_server("lab").headers and deleted[-1] == "s2"
    finally:
        await host.close_async()


async def test_instruction_budget_exhaustion(tmp_path):
    host = build_state(tmp_path / "home")
    try:
        cfg = await launch(host, tmp_path, maxInstructionBytes=4, reconnect=dict(initialDelayMs=20, maxAttempts=1))
        await until(lambda: cfg.status == "error")
        assert cfg.lastError == "MCP_INSTRUCTIONS_TOO_LARGE"
        assert not cfg.tools and (tmp_path / "starts").read_text() == "2"
    finally:
        await host.close_async()

async def test_cancel_one_request_and_restart_host(tmp_path):
    home = tmp_path / "home"
    host = build_state(home)
    try:
        cfg = await launch(host, tmp_path, env={"LAB_TOKEN": "not-public"})
        assert "not-public" not in str(cfg.to_dict()) and not cfg.to_dict()["args"]
        signal = asyncio.Event()
        held = asyncio.create_task(host.mcp.call_tool("lab", "status", {"hold": True}, signal=signal))
        await until(lambda: "tools/call status" in (tmp_path / "events").read_text())
        signal.set()
        with pytest.raises(asyncio.CancelledError):
            await held
        reply = await host.mcp.call_tool("lab", "status", {})
        assert "G1 " in reply["content"][0]["text"]
        assert "notifications/cancelled" in (tmp_path / "events").read_text()
        tool = host.registry.resolve("mcp__lab__status")
        value = tool.project_result(dict(content=[dict(type="text", text="测" * 5000)] * 2))
        assert len(tool.render({}, value)[0].text.encode()) <= 8192
        assert len(value["content"][0]["text"]) == 5000
    finally:
        await host.close_async()

    host = build_state(home)
    try:
        assert not host.registry.resolve("mcp__lab__status")
        await host.mcp.start()
        assert host.mcp.get_server("lab").env["LAB_TOKEN"] == "not-public"
        assert "LARK2" in str(host.mcp.prompt(context(host).session))
        assert host.registry.resolve("mcp__lab__status")
    finally:
        await host.close_async()


async def test_disabled_reconnect(tmp_path):
    host = build_state(tmp_path / "home")
    try:
        cfg = await launch(host, tmp_path, reconnect={"enabled": False})
        with pytest.raises(HarnessError):
            await host.mcp.call_tool("lab", "record", {})
        await until(host.mcp.links["lab"].task.done)
        assert cfg.status == "disconnected"
        assert (tmp_path / "starts").read_text() == "1"
        assert host.registry.resolve("mcp__lab__record")
        assert "LARK" not in str(host.mcp.prompt(context(host).session))
        assert (await host.mcp.test_connection("lab"))["ok"]
        assert (tmp_path / "starts").read_text() == "2"
    finally:
        await host.close_async()
