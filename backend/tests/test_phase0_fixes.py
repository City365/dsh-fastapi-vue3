"""Phase 0 regression tests pinning all 10 backend fixes (B1-B10)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from dsh.contracts.errors import HarnessError
from dsh.contracts.events import IgnorableEvent, TurnStartData, parse_event
from dsh.contracts.llm import (
    BlockEndChunk,
    BlockStartChunk,
    ErrorFinishReason,
    FinishChunk,
    GenerateOptions,
    LlmFailure,
    StopFinishReason,
    TextDeltaChunk,
    ToolCallDeltaChunk,
    ToolCallsFinishReason,
)
from dsh.contracts.messages import TextBlock, ToolCallBlock, create_user_message
from dsh.contracts.tools import ToolDefinition, ToolExecutionSuccess, ToolRunContext
from dsh.core.agent import Agent, LoopConfig
from dsh.core.agent_loop import AgentLoop
from dsh.core.session import Session, build_session_header
from dsh.core.system_prompt import SystemPromptAssembler
from dsh.llm.deepseek import DeepSeekAdapter, _classify_error
from dsh.server.app import create_app
from dsh.server.state import build_state
from dsh.session.persistence_jsonl import JsonlSessionStore
from dsh.tools.pipeline import ToolPipeline
from dsh.tools.registry import ToolRegistry
from dsh.tools.web import (
    assert_public_http_url,
    extract_html_text,
    http_fetch_provider,
    make_deepseek_search_provider,
)


# ---------------------------------------------------------------------------
# B1: API key hot-reload (update + clear) on live DeepSeekAdapter
# ---------------------------------------------------------------------------


def test_b1_settings_api_key_hot_reloads_and_clears_adapter(tmp_path: Path) -> None:
    state = build_state(tmp_path)
    deepseek = state.adapters["deepseek"]

    state.update_settings({"apiKey": "sk-live-1234567890"})
    assert deepseek.api_key == "sk-live-1234567890"
    assert deepseek.available is True

    state.update_settings({"apiKey": None})
    assert deepseek.api_key is None
    assert deepseek.available is False


# ---------------------------------------------------------------------------
# B2: Per-session cwd isolation + pipeline.set_cwd hot update
# ---------------------------------------------------------------------------


async def test_b2_per_session_cwd_isolation(tmp_path: Path) -> None:
    dir_a = tmp_path / "proj-a"
    dir_b = tmp_path / "proj-b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "only_a.txt").write_text("alpha", encoding="utf-8")
    (dir_b / "only_b.txt").write_text("beta", encoding="utf-8")

    state = build_state(tmp_path / "home")
    res_a = await state.pipeline.execute(
        call_id="c-a",
        name="read",
        arguments=json.dumps({"path": "only_a.txt"}),
        session_id="s-a",
        cwd=str(dir_a),
    )
    assert res_a.isError is False
    assert "alpha" in res_a.content[0].text

    res_b = await state.pipeline.execute(
        call_id="c-b",
        name="read",
        arguments=json.dumps({"path": "only_b.txt"}),
        session_id="s-b",
        cwd=str(dir_b),
    )
    assert res_b.isError is False
    assert "beta" in res_b.content[0].text

    state.update_settings({"cwd": str(dir_b)})
    assert state.pipeline.cwd == str(dir_b)


# ---------------------------------------------------------------------------
# B3: Context-overflow & quota error classification in DeepSeekAdapter
# ---------------------------------------------------------------------------


async def test_b3_deepseek_classifies_context_overflow_and_quota() -> None:
    assert _classify_error(400, "This model's maximum context length is 131072 tokens") == "CONTEXT_WINDOW_EXCEEDED"
    assert _classify_error(400, "prompt is too long", '{"code":"context_length_exceeded"}') == "CONTEXT_WINDOW_EXCEEDED"
    assert _classify_error(402, "Insufficient Balance") == "INSUFFICIENT_QUOTA"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "This model's maximum context length is 1048576 tokens."}},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = DeepSeekAdapter(api_key="sk-test", client=client)
    msg = create_user_message([TextBlock(text="hi")]).model_dump(mode="json", by_alias=True, exclude_none=True)
    options = GenerateOptions(provider="deepseek", model="deepseek-flash", messages=[msg])
    with pytest.raises(HarnessError) as exc_info:
        async for _ in adapter.stream(options):
            pass
    assert exc_info.value.code == "CONTEXT_WINDOW_EXCEEDED"
    await client.aclose()


# ---------------------------------------------------------------------------
# B4: Real SSRF-protected http_fetch_provider & DeepSeek Search API provider
# ---------------------------------------------------------------------------


async def test_b4_web_fetch_ssrf_and_html_extraction() -> None:
    for blocked in (
        "http://localhost:8770/api/settings",
        "http://127.0.0.1:8080/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/secret",
        "file:///etc/passwd",
    ):
        with pytest.raises(HarnessError) as exc_info:
            await assert_public_http_url(blocked)
        assert exc_info.value.code in ("WEB_SSRF_BLOCKED", "WEB_INVALID_URL")

    html = "<html><head><style>body{color:red}</style><script>alert(1)</script></head><body><h1>Title</h1><p>Hello world</p></body></html>"
    extracted = extract_html_text(html)
    assert "Title" in extracted
    assert "Hello world" in extracted
    assert "alert" not in extracted
    assert "color:red" not in extracted

    def fetch_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, text=html)

    client = httpx.AsyncClient(transport=httpx.MockTransport(fetch_handler))
    text = await http_fetch_provider("https://93.184.216.34/doc", client=client)
    assert "Title" in text and "Hello world" in text
    await client.aclose()


async def test_b4_deepseek_search_provider_protocol() -> None:
    unconfigured = make_deepseek_search_provider(lambda: None)
    with pytest.raises(HarnessError) as exc_info:
        await unconfigured(["hello"], 5)
    assert exc_info.value.code == "WEB_SEARCH_UNCONFIGURED"

    seen: list[dict[str, Any]] = []

    def search_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/tools/search"
        assert request.headers["authorization"] == "Bearer sk-search"
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://example.org/a",
                        "title": "Result A",
                        "snippet": "Snippet A",
                        "summary": "Summary A",
                        "date": "2026-12-08",
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(search_handler))
    provider = make_deepseek_search_provider(lambda: "sk-search", client=client)
    out = await provider(["deepseek harness"], 5)
    assert seen == [{"query": "deepseek harness", "count": 5, "need_content": False}]
    assert out["sources"][0]["url"] == "https://example.org/a"
    assert out["sources"][0]["publishedAt"] == "2026-12-08"
    await client.aclose()


# ---------------------------------------------------------------------------
# B5 & B7: Parallel concurrency-safe tools, abort pairing repair, retry classification
# ---------------------------------------------------------------------------


class _ConcurrentTool(ToolDefinition):
    name = "parallel_probe"
    description = "Concurrent probe"
    parameters = {"type": "object", "properties": {"id": {"type": "string"}}}

    def __init__(self, tracker: dict[str, int]) -> None:
        self._tracker = tracker

    def is_concurrency_safe(self, args: Any) -> bool:
        return True

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        self._tracker["active"] += 1
        self._tracker["peak"] = max(self._tracker["peak"], self._tracker["active"])
        await asyncio.sleep(0.03)
        self._tracker["active"] -= 1
        return {"id": args.get("id")}

    def render(self, args: Any, value: Any) -> list[Any]:
        return [TextBlock(text=f"ok:{value['id']}")]


class _ScriptedLlm:
    def __init__(self, scripts: list[list[Any]]) -> None:
        self._scripts = list(scripts)
        self.calls = 0

    async def stream(self, options: Any):
        self.calls += 1
        script = self._scripts.pop(0) if len(self._scripts) > 1 else self._scripts[0]
        for chunk in script:
            yield chunk


async def test_b5_parallel_tools_and_abort_pairing() -> None:
    tracker = {"active": 0, "peak": 0}
    registry = ToolRegistry()
    registry.register(_ConcurrentTool(tracker))
    pipeline = ToolPipeline(registry, cwd=".")

    two_calls = [
        BlockStartChunk(index=0, blockType="tool-call"),
        ToolCallDeltaChunk(index=0, id="c1", name="parallel_probe", argumentsDelta='{"id":"1"}'),
        BlockEndChunk(index=0, block=ToolCallBlock(id="c1", name="parallel_probe", arguments='{"id":"1"}')),
        BlockStartChunk(index=1, blockType="tool-call"),
        ToolCallDeltaChunk(index=1, id="c2", name="parallel_probe", argumentsDelta='{"id":"2"}'),
        BlockEndChunk(index=1, block=ToolCallBlock(id="c2", name="parallel_probe", arguments='{"id":"2"}')),
        FinishChunk(reason=ToolCallsFinishReason()),
    ]
    done_text = [
        BlockStartChunk(index=0, blockType="text"),
        TextDeltaChunk(index=0, text="done"),
        BlockEndChunk(index=0, block=TextBlock(text="done")),
        FinishChunk(reason=StopFinishReason()),
    ]

    session = Session(build_session_header("s-par", {"cwd": "."}))
    agent = Agent(
        session=session,
        llm=_ScriptedLlm([two_calls, done_text]),  # type: ignore[arg-type]
        tools=registry,
        pipeline=pipeline,
        prompt=SystemPromptAssembler(cwd="."),
        config=LoopConfig(),
    )
    agent.enqueue(create_user_message([TextBlock(text="run both")]))
    await agent.run()
    assert tracker["peak"] == 2
    assert [e.data.message.toolCallId for e in session.events if e.type == "tool/result"] == ["c1", "c2"]


class _AbortingTool(ToolDefinition):
    name = "abort_step"
    description = "Cancels the agent on first call"
    parameters = {"type": "object", "properties": {"id": {"type": "string"}}}

    def __init__(self, on_run: Any) -> None:
        self._on_run = on_run

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        self._on_run()
        return {"ok": True}

    def render(self, args: Any, value: Any) -> list[Any]:
        return [TextBlock(text="ok")]


async def test_b5_abort_mid_tool_batch_repairs_all_remaining_tool_results() -> None:
    session = Session(build_session_header("s-abort-pair", {"cwd": "."}))
    registry = ToolRegistry()
    holder: dict[str, Agent] = {}
    registry.register(_AbortingTool(lambda: holder["agent"].cancel()))
    pipeline = ToolPipeline(registry, cwd=".")

    two_seq_calls = [
        BlockStartChunk(index=0, blockType="tool-call"),
        ToolCallDeltaChunk(index=0, id="call-a", name="abort_step", argumentsDelta='{"id":"a"}'),
        BlockEndChunk(index=0, block=ToolCallBlock(id="call-a", name="abort_step", arguments='{"id":"a"}')),
        BlockStartChunk(index=1, blockType="tool-call"),
        ToolCallDeltaChunk(index=1, id="call-b", name="abort_step", argumentsDelta='{"id":"b"}'),
        BlockEndChunk(index=1, block=ToolCallBlock(id="call-b", name="abort_step", arguments='{"id":"b"}')),
        FinishChunk(reason=ToolCallsFinishReason()),
    ]
    agent = Agent(
        session=session,
        llm=_ScriptedLlm([two_seq_calls]),  # type: ignore[arg-type]
        tools=registry,
        pipeline=pipeline,
        prompt=SystemPromptAssembler(cwd="."),
        config=LoopConfig(),
    )
    holder["agent"] = agent
    agent.enqueue(create_user_message([TextBlock(text="run two")]))
    await agent.run()

    results = [e for e in session.events if e.type == "tool/result"]
    assert [e.data.message.toolCallId for e in results] == ["call-a", "call-b"]
    assert results[1].data.message.isError is True
    assert results[1].data.error["code"] == "ABORTED_BEFORE_DISPATCH"
    assert session.last_event_of("turn/end").data.reason.kind == "aborted"


async def test_b7_non_retryable_failure_does_not_retry() -> None:
    failure = LlmFailure(message="missing key", code="MISSING_CREDENTIAL")
    llm = _ScriptedLlm([[FinishChunk(reason=ErrorFinishReason(failure=failure))]])
    session = Session(build_session_header("s-noretry", {"cwd": "."}))
    registry = ToolRegistry()
    agent = Agent(
        session=session,
        llm=llm,  # type: ignore[arg-type]
        tools=registry,
        pipeline=ToolPipeline(registry, cwd="."),
        prompt=SystemPromptAssembler(cwd="."),
        config=LoopConfig(retry_limit=3, retry_base_delay_ms=1),
    )
    agent.enqueue(create_user_message([TextBlock(text="hi")]))
    await agent.run()
    assert llm.calls == 1
    assert session.last_event_of("turn/end").data.reason.error.code == "MISSING_CREDENTIAL"


# ---------------------------------------------------------------------------
# B6, B9, B10: ignorable events, TS single-file JSONL + legacy read, LLM title, PATCH model
# ---------------------------------------------------------------------------


def test_b6_ignorable_event_accepted_and_legacy_header_readable(tmp_path: Path) -> None:
    parsed = parse_event({"type": "future/optional", "seq": 0, "time": 1, "ignorable": True, "data": {"x": 1}})
    assert isinstance(parsed, IgnorableEvent)
    assert parsed.type == "future/optional"

    with pytest.raises(ValueError):
        parse_event({"type": "future/required", "seq": 0, "time": 1, "data": {}})

    # Legacy header.json + header-less session.v4.jsonl stays readable and exports with Line-1 TS header.
    store = JsonlSessionStore(tmp_path / "sessions")
    legacy_dir = tmp_path / "sessions" / "legacy-1"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "header.json").write_text(
        json.dumps({"version": 4, "id": "legacy-1", "createdAt": 1000, "isSeeded": False, "model": "deepseek-flash"}),
        encoding="utf-8",
    )
    (legacy_dir / "session.v4.jsonl").write_text(
        json.dumps({"type": "turn/start", "seq": 0, "time": 1001, "data": {"turn": 1}}) + "\n",
        encoding="utf-8",
    )
    reopened = store.get("legacy-1")
    assert reopened.id == "legacy-1"
    assert len(reopened.events) == 1
    exported_lines = [json.loads(line) for line in store.export_jsonl("legacy-1").splitlines() if line]
    assert exported_lines[0]["type"] == "session"
    assert exported_lines[0]["id"] == "legacy-1"
    assert exported_lines[1]["type"] == "turn/start"


def test_b9_and_b10_llm_title_source_and_per_session_model_switch(tmp_path: Path) -> None:
    state = build_state(tmp_path)
    app = create_app(state)
    client = TestClient(app)

    created = client.post("/api/sessions", json={"provider": "mock", "model": "mock-echo"}).json()["session"]
    sid = created["header"]["id"]

    # B9: persist_title with source="llm" succeeds without ValueError
    assert state.persist_title(sid, "Generated Summary Title") is True
    assert state.session(sid).header.title == "Generated Summary Title"
    assert state.session(sid).header.titleSource == "llm"

    # B10: PATCH /api/sessions/{id}/model updates only this session
    resp = client.patch(f"/api/sessions/{sid}/model", json={"provider": "deepseek", "model": "deepseek-v4-pro"})
    assert resp.status_code == 200
    assert resp.json() == {"provider": "deepseek", "model": "deepseek-v4-pro"}
    snap = client.get(f"/api/sessions/{sid}").json()
    assert snap["model"] == {"provider": "deepseek", "model": "deepseek-v4-pro"}
