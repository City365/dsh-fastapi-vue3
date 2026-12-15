import asyncio
import json
import os
from pathlib import Path

import pytest

from dsh.contracts import HarnessError
from dsh.server.state import build_state
from dsh.tools.browser import BrowserProvider
from dsh.tools.browser_mcp import attributed, bounded, ResourceTool
from test_browser_use import approve, context, site  # noqa: F401


def test_literal_instructions_and_utf8_limits():
    assert attributed("test", "  ") == ""
    header = "### MCP server: test\n\n"
    assert attributed("test", "a" * (32768 - len(header))).startswith(header)
    with pytest.raises(HarnessError, match="too large"):
        attributed("test", "界" * 11000)
    result = bounded("中" * 10000)
    assert "truncated" in result and len(result.encode()) <= 8192 and "�" not in result


def test_binary_projection_preserves_program_value():
    class Provider:
        name = "test"
    tool = ResourceTool(Provider(), "read_mcp_resource")
    value = {"contents": [{"blob": "Zml4dHVyZQ=="}]}
    text = tool.render({}, value)[0].text
    assert "binary resource" in text and "Zml4dHVyZQ==" not in text
    assert value["contents"][0]["blob"] == "Zml4dHVyZQ=="


async def test_wrong_server_before_approval(tmp_path, monkeypatch):
    monkeypatch.delenv("DSH_BROWSER_ORIGINS", raising=False)
    host = build_state(tmp_path / "home")
    try:
        provider = BrowserProvider(host, "https://example.org")
        ctx = context(host)
        tool = ResourceTool(provider, "list_mcp_resources")
        for args in [{}, {"server": "other"}, {"server": provider.name, "uri": "test://x"}]:
            with pytest.raises(HarnessError):
                await tool.execute(args, ctx)
        assert not host.permissions.list_pending(ctx.session_id)
        assert not provider.connections
    finally:
        await host.close_async()


live = pytest.mark.skipif(not os.getenv("DSH_BROWSER_EXECUTABLE"), reason="Requires dedicated Chromium")


@live
async def test_wire_resources_instructions_and_cancellation(tmp_path, monkeypatch, site):
    monkeypatch.setenv("DSH_BROWSER_ORIGINS", site[0])
    host = build_state(tmp_path / "home")
    try:
        one, other = context(host), context(host)
        provider = host.browser
        provider.command[1] = str(Path(__file__).with_name("browser_resource_fixture.cjs"))
        server = provider.name
        listing = host.registry.resolve("list_mcp_resources")
        read = host.registry.resolve("read_mcp_resource")
        assert not provider.debug
        assert not host.registry.resolve("mcp__playwright-mcp__browser_console_messages")
        prompt = lambda ctx: "\n".join(host._session_dynamic_prompt_sections(ctx.session))
        assert "Literal" not in prompt(one)
        assert 'tools["mcp__playwright-mcp__browser_snapshot"]' in prompt(one)
        task = asyncio.create_task(listing.execute(dict(server=server), one))
        first = await approve(host, one, task)
        assert first["resources"] == [{"uri": "test://one"}]
        assert prompt(one).count("Literal {{cwd}}") == 1
        assert "Literal" not in prompt(other)
        page = await listing.execute(dict(server=server, cursor=first["nextCursor"]), one)
        assert page["resources"][0]["uri"] == "test://two"
        templates = host.registry.resolve("list_mcp_resource_templates")
        assert (await templates.execute(dict(server=server), one))["resourceTemplates"]
        raw = await read.execute(dict(server=server, uri="test://one"), one)
        assert raw["contents"][0]["blob"] == "Zml4dHVyZQ=="
        rendered = read.render({}, raw)[0].text
        assert "Zml4dHVyZQ==" not in rendered and len(rendered.encode()) <= 8192
        slow = asyncio.create_task(read.execute(dict(server=server, uri="test://slow"), one))
        await asyncio.sleep(.15)
        queued = asyncio.create_task(listing.execute(dict(server=server), one))
        await asyncio.sleep(.1)
        assert not slow.done() and not queued.done()
        host.interrupt(one.session_id)
        for work in (slow, queued):
            with pytest.raises(HarnessError):
                await asyncio.wait_for(work, 3)
        assert "Literal" not in prompt(one)
    finally:
        await host.close_async()


@live
@pytest.mark.parametrize("server", ["playwright-mcp", "chrome-devtools-mcp"])
async def test_diagnostics_and_real_capabilities(tmp_path, site, monkeypatch, server):
    monkeypatch.setenv("DSH_BROWSER_ORIGINS", site[0])
    monkeypatch.setenv("DSH_BROWSER_PROVIDER", server)
    monkeypatch.setenv("DSH_BROWSER_DEBUG_TOOLS", "1")
    host = build_state(tmp_path / "home")
    try:
        ctx = context(host)
        dev = server == "chrome-devtools-mcp"

        async def call(method, **args):
            tool = host.registry.resolve(f"mcp__{server}__{method}")
            assert tool
            result = await tool.execute(args, ctx)
            return json.dumps(result["content"])

        first = asyncio.create_task(host.registry.resolve("list_mcp_resources").execute(dict(server=server), ctx))
        assert await approve(host, ctx, first) == {"resources": []}
        templates = host.registry.resolve("list_mcp_resource_templates")
        assert await templates.execute(dict(server=server), ctx) == {"resourceTemplates": []}
        with pytest.raises(HarnessError, match="MCP_RESOURCE_UNAVAILABLE"):
            await host.registry.resolve("read_mcp_resource").execute(dict(server=server, uri="test://missing"), ctx)
        await call("navigate_page" if dev else "browser_navigate", url=site[0] + "/diagnostics")
        logs = await call("list_console_messages") if dev else await call("browser_console_messages", level="info")
        assert "QA-WARNING-162" in logs and "DO_NOT_COPY" not in logs
        network = await call("list_network_requests") if dev else await call("browser_network_requests", static=True)
        assert "/meta" in network and "PRIVATE_QUERY" not in network
        if dev:
            with pytest.raises(HarnessError, match="BROWSER_DENIED"):
                await call("emulate", extraHttpHeaders="{}")
            with pytest.raises(HarnessError, match="BROWSER_DENIED"):
                await call("performance_start_trace", reload=True)
            await call("emulate", colorScheme="dark")
            await call("performance_start_trace", autoStop=False)
            assert await call("performance_stop_trace")
            assert site[1].count("/diagnostics") == 1
        assert len(host.browser.prompt(ctx.session)) == 1
    finally:
        await host.close_async()


def test_diagnostic_budget_and_attached_tool_subset():
    import shutil
    import subprocess

    if not shutil.which("node"):
        pytest.skip("requires Node")
    script = """
    const m = require('./browser-mcp.cjs')
    const assert = require('node:assert/strict')
    process.env.DSH_BROWSER_DEBUG_TOOLS = '1'
    const attached = m.debugNames(true, true)
    assert(attached.includes('list_network_requests'))
    assert(!attached.includes('emulate') && !attached.includes('performance_start_trace'))
    assert(!attached.includes('get_network_request'))
    const project = (name, text) => m.project(name, {content: [{type:'text',text}]}, () => true).content[0].text
    const result = project('browser_console_messages', '界 '.repeat(5000))
    assert(Buffer.byteLength(result) <= 8192 && result.includes('truncated'))
    assert.equal(project('get_console_message', 'cookie:' + String.fromCharCode(10) + 'private'), '[redacted]')
    assert.equal(m.parameters('list_console_messages', {pageSize:500}).pageSize, 50)
    assert.equal(m.parameters('performance_start_trace', {}).reload, false)
    """
    subprocess.run([shutil.which("node"), "-e", script], check=True, timeout=8,
                   cwd=Path(__file__).resolve().parents[2] / "frontend/scripts")
