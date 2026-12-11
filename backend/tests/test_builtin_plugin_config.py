"""End-to-end verification that all four built-in plugin configurations persist and take effect."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from dsh.contracts import HarnessError, LlmCallConfig, ToolCallBlock, ToolDefinition, ToolRunContext
from dsh.core.agent import Agent, LoopConfig
from dsh.core.agent_loop import LoopCompaction
from dsh.llm import LlmRuntime, MockAdapter
from dsh.core.system_prompt import SystemPromptAssembler
from dsh.server.app import create_app
from dsh.server.state import build_state
from dsh.session import JsonlSessionStore
from dsh.subagent import SubagentManager
from dsh.tools.bash import BashTool
from dsh.tools.pipeline import ToolPipeline
from dsh.tools.registry import ToolRegistry
from dsh.tools.web import make_deepseek_fetch_provider


def test_builtin_config_api_persistence_and_validation(tmp_path: Path) -> None:
    app = create_app(build_state(tmp_path))
    with TestClient(app) as client:
        res = client.get("/api/plugins/builtin/config")
        assert res.status_code == 200
        body = res.json()
        assert body["config"] == body["defaults"]
        assert body["config"]["subagent"]["maxDepth"] == 3
        assert body["config"]["agentLoop"]["maxParallelTools"] == 8
        assert body["config"]["terminal"]["timeoutMs"] == 120_000
        assert any(p["id"] == "deepseek-fetch-api" for p in body["webProviders"]["fetch"])

        # Reject out-of-range values
        bad = client.put("/api/plugins/builtin/config", json={"terminal": {"timeoutMs": 500}})
        assert bad.status_code == 400
        assert bad.json()["error"]["code"] == "INVALID_REQUEST"

        bad_search = client.put("/api/plugins/builtin/config", json={"webSearch": {"searchProvider": "unknown"}})
        assert bad_search.status_code == 400

        # Apply valid partial update across all four cards
        updated = client.put(
            "/api/plugins/builtin/config",
            json={
                "subagent": {
                    "maxDepth": 1,
                    "maxParallel": 4,
                    "defaultModel": "deepseek-chat",
                    "allowModelChoice": True,
                },
                "webSearch": {
                    "searchProvider": "disabled",
                    "searchMaxResults": 25,
                    "fetchProvider": "deepseek-fetch-api",
                    "fetchTimeoutMs": 45_000,
                },
                "agentLoop": {
                    "maxParallelTools": 2,
                    "maxSteps": 15,
                    "autoCompact": False,
                },
                "terminal": {
                    "timeoutMs": 30_000,
                    "maxOutputBytes": 16_384,
                },
            },
        )
        assert updated.status_code == 200
        cfg = updated.json()["config"]
        assert cfg["subagent"] == {
            "maxDepth": 1,
            "maxParallel": 4,
            "defaultModel": "deepseek-chat",
            "allowModelChoice": True,
        }
        assert cfg["webSearch"]["searchProvider"] == "disabled"
        assert cfg["webSearch"]["fetchProvider"] == "deepseek-fetch-api"
        assert cfg["agentLoop"] == {"maxParallelTools": 2, "maxSteps": 15, "autoCompact": False}
        assert cfg["terminal"] == {"timeoutMs": 30_000, "maxOutputBytes": 16_384}

        # Verify /api/plugins/builtin reflects live values
        inv = client.get("/api/plugins/builtin")
        assert inv.status_code == 200
        session_plugins = {p["id"]: p for p in inv.json()["sessionPlugins"]}
        assert session_plugins["tool-bash"]["config"]["timeoutMs"] == 30_000
        assert session_plugins["tool-bash"]["config"]["maxOutputBytes"] == 16_384
        assert session_plugins["tool-subagent"]["config"]["maxDelegationDepth"] == 1
        assert session_plugins["tool-subagent"]["config"]["maxParallel"] == 4
        assert session_plugins["tool-web"]["config"]["fetchProvider"] == "deepseek-fetch-api"

    # Restart against the same home and verify persistence
    saved_file = tmp_path / "builtin-plugins.json"
    assert saved_file.is_file()
    reloaded = build_state(tmp_path)
    assert reloaded.builtin_config.subagent.maxDepth == 1
    assert reloaded.builtin_config.subagent.maxParallel == 4
    assert reloaded.builtin_config.agentLoop.maxParallelTools == 2
    assert reloaded.builtin_config.agentLoop.maxSteps == 15
    assert reloaded.builtin_config.agentLoop.autoCompact is False
    assert reloaded.builtin_config.terminal.timeoutMs == 30_000
    assert reloaded.builtin_config.terminal.maxOutputBytes == 16_384
    assert reloaded.subagents.max_depth == 1
    assert reloaded.subagents.max_parallel == 4
    assert reloaded.loop.config.max_parallel_tools == 2
    assert reloaded.loop.config.max_steps == 15
    if reloaded.compaction is not None:
        assert reloaded.compaction.auto_enabled is False


@pytest.mark.asyncio
async def test_subagent_limits_and_model_selection_enforce(tmp_path: Path) -> None:
    gate = asyncio.Event()

    async def slow_runner(record: Any, prompt: str) -> str:
        await gate.wait()
        return f"done:{prompt}"

    mgr = SubagentManager(max_depth=1, max_parallel=1, runner=slow_runner)
    first = await mgr.invoke("root-1", "task 1")
    assert first.status == "running"

    # Parallel limit = 1 rejects second concurrent subagent under the same root
    with pytest.raises(HarnessError) as cap_err:
        await mgr.invoke("root-1", "task 2")
    assert cap_err.value.code == "SUBAGENT_CAPACITY_EXCEEDED"

    # Depth limit = 1 rejects nested child delegation
    with pytest.raises(HarnessError) as depth_err:
        await mgr.invoke(first.id, "nested")
    assert depth_err.value.code == "DELEGATION_DEPTH_EXCEEDED"

    # Releasing the first task frees capacity
    gate.set()
    await mgr.wait_agent("root-1", first.id, timeout_seconds=2.0)
    second = await mgr.invoke("root-1", "task 2")
    await mgr.wait_agent("root-1", second.id, timeout_seconds=2.0)
    assert second.status == "completed"

    # Model selection via AppState: defaultModel and allowModelChoice
    state = build_state(tmp_path)
    parent = state.create_session(title="parent")
    state.update_builtin_config_patch(
        {
            "subagent": {
                "defaultModel": "mock/mock-custom-default",
                "allowModelChoice": False,
            }
        }
    )
    # Use a no-op runner so we only inspect prepared session model
    async def quick_runner(record: Any, prompt: str) -> str:
        return "ok"

    state.subagents.set_runner(quick_runner)

    # allowModelChoice=False ignores requested model and uses defaultModel
    rec1 = await state.subagents.invoke(parent.id, "first", model="mock/override-model")
    await state.subagents.wait_agent(parent.id, rec1.id, timeout_seconds=2.0)
    assert rec1.provider == "mock"
    assert rec1.model == "mock-custom-default"

    # allowModelChoice=True honors explicit requested model
    state.update_builtin_config_patch({"subagent": {"allowModelChoice": True}})
    rec2 = await state.subagents.invoke(parent.id, "second", model="mock/override-model")
    await state.subagents.wait_agent(parent.id, rec2.id, timeout_seconds=2.0)
    assert rec2.provider == "mock"
    assert rec2.model == "override-model"


@pytest.mark.asyncio
async def test_web_search_and_fetch_config_enforces(tmp_path: Path) -> None:
    state = build_state(tmp_path)
    sess = state.create_session(title="web-check")
    raw_schemas = [{"name": "web_search"}, {"name": "web_fetch"}, {"name": "read"}]

    # Enabled by default
    visible = [s["name"] for s in state._filter_session_tools(sess, raw_schemas)]
    assert "web_search" in visible
    assert "web_fetch" in visible

    # Disable both search and fetch
    state.update_builtin_config_patch(
        {
            "webSearch": {
                "searchProvider": "disabled",
                "searchMaxResults": 17,
                "fetchProvider": "disabled",
                "fetchTimeoutMs": 12_000,
            }
        }
    )
    filtered = [s["name"] for s in state._filter_session_tools(sess, raw_schemas)]
    assert "web_search" not in filtered
    assert "web_fetch" not in filtered

    search_tool = state.registry.resolve("web_search")
    fetch_tool = state.registry.resolve("web_fetch")
    assert search_tool is not None and fetch_tool is not None
    assert search_tool._max_results == 17
    assert fetch_tool.timeout_ms == 12_000

    search_ctx = ToolRunContext(
        session_id=sess.id,
        call_id="c1",
        name="web_search",
        arguments={"queries": ["test"]},
        cwd=str(tmp_path),
    )
    with pytest.raises(HarnessError) as s_err:
        await search_tool.execute({"queries": ["test"]}, search_ctx)
    assert s_err.value.code == "WEB_SEARCH_DISABLED"

    fetch_ctx = ToolRunContext(
        session_id=sess.id,
        call_id="c2",
        name="web_fetch",
        arguments={"url": "https://example.com"},
        cwd=str(tmp_path),
    )
    with pytest.raises(HarnessError) as f_err:
        await fetch_tool.execute({"url": "https://example.com"}, fetch_ctx)
    assert f_err.value.code == "WEB_FETCH_DISABLED"

    # DeepSeek Fetch API provider protocol
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"content": "# Fetched Markdown"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as mock_client:
        provider = make_deepseek_fetch_provider(lambda: "sk-test-key", client=mock_client)
        md = await provider("https://example.com/docs")
    assert md == "# Fetched Markdown"
    assert captured["url"].endswith("/fetch")
    assert captured["auth"] == "Bearer sk-test-key"
    assert captured["body"] == {"url": "https://example.com/docs"}


@pytest.mark.asyncio
async def test_agent_loop_parallel_cap_and_auto_compact_toggle(tmp_path: Path) -> None:
    active = 0
    peak = 0

    class ConcurrentReadTool(ToolDefinition):
        name = "probe_parallel"
        description = "probe"
        parameters: dict[str, Any] = {"type": "object", "properties": {"id": {"type": "string"}}}

        def is_concurrency_safe(self, args: Any) -> bool:
            return True

        async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            return {"id": args.get("id")}

    store = JsonlSessionStore(tmp_path / "sessions")
    session = store.create(cwd=str(tmp_path), model="mock-fast")
    llm = LlmRuntime()
    llm.register(MockAdapter())
    registry = ToolRegistry()
    registry.register(ConcurrentReadTool())
    pipeline = ToolPipeline(registry, cwd=str(tmp_path))
    prompt = SystemPromptAssembler(cwd=str(tmp_path))
    calls = [
        ToolCallBlock(id=f"call_{i}", name="probe_parallel", arguments=json.dumps({"id": str(i)}))
        for i in range(4)
    ]

    # max_parallel_tools = 1 forces strict sequential execution
    agent_seq = Agent(
        session=session,
        llm=llm,
        tools=registry,
        pipeline=pipeline,
        prompt=prompt,
        config=LoopConfig(model=LlmCallConfig(provider="mock", model="mock-fast"), max_parallel_tools=1),
    )
    peak = 0
    await agent_seq._run_tools(1, 1, calls)
    assert peak == 1

    # max_parallel_tools = 2 caps concurrency at 2
    agent_cap2 = Agent(
        session=session,
        llm=llm,
        tools=registry,
        pipeline=pipeline,
        prompt=prompt,
        config=LoopConfig(model=LlmCallConfig(provider="mock", model="mock-fast"), max_parallel_tools=2),
    )
    peak = 0
    await agent_cap2._run_tools(2, 1, calls)
    assert peak == 2

    # LoopCompaction.auto_enabled gates automatic hooks
    called = 0

    class DummyEngine:
        async def compact_if_needed(self, agent: Any, trigger: str, signal: Any = None) -> Any:
            nonlocal called
            called += 1
            return {"trigger": trigger}

    seam = LoopCompaction(DummyEngine(), auto_enabled=False)
    assert await seam.before_step(agent_seq) is None
    assert await seam.recover_overflow(agent_seq) is False
    assert called == 0
    seam.auto_enabled = True
    assert await seam.before_step(agent_seq) == {"trigger": "pressure"}
    assert called == 1


@pytest.mark.asyncio
async def test_terminal_timeout_and_max_output_bytes_enforce(tmp_path: Path) -> None:
    tool = BashTool()
    tool.configure(default_timeout_ms=15_000, max_output_bytes=64)
    assert tool._default_timeout_ms == 15_000
    assert tool._max_output_bytes == 64

    args = {
        "description": "emit > 64 bytes",
        "command": "echo " + ("A" * 200),
    }
    ctx = ToolRunContext(
        session_id="sess-term",
        call_id="c-term",
        name="bash",
        arguments=args,
        cwd=str(tmp_path),
    )
    res = await tool.execute(args, ctx)
    assert res["timeoutMs"] == 15_000
    assert res["stdout"]["truncated"] is True
    assert len(res["stdout"]["text"].encode("utf-8")) <= 64
