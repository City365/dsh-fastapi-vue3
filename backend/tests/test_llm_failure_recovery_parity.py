"""Regression tests for tool dispatch and LLM failure-recovery parity with DSH 0.2.2-rc.5.

Covers all 5 findings from the rc.5 recovery review:
1. Tool dispatch reads ``self.config`` (not ``self._config``) so tool calls execute and emit paired ``tool/result``.
2. Premature EOF without provider stop reason settles as ``STREAM_CLOSED`` (never fabricated ``stop``).
3. Empty ``stop`` response settles as ``EMPTY_RESPONSE`` (never empty ``assistant/message``).
4. HTTP 429 preserves ``Retry-After`` (ms), ``requestId``, honors provider backoff, and logs ``llm/retry`` + ``llm/retry-started``.
5. ``content_filter`` / ``refusal`` classifies as non-retryable ``CONTENT_REFUSED`` with billed usage and disjoint ``cacheWriteTokens``.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from dsh.contracts.llm import GenerateOptions, LlmCallConfig
from dsh.contracts.messages import TextBlock, create_user_message
from dsh.core.agent import Agent, LoopConfig
from dsh.core.session import Session, build_session_header
from dsh.core.system_prompt import SystemPromptAssembler
from dsh.llm import DeepSeekAdapter, LlmRuntime, MockAdapter
from dsh.tools.pipeline import ToolPipeline
from dsh.tools.registry import ToolRegistry
from dsh.tools.todo import TodoWriteTool


def _sse_complete(*frames: str) -> bytes:
    lines = [f"data: {frame}\n\n" for frame in frames]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def _sse_truncated(*frames: str) -> bytes:
    """SSE payload truncated before any finish_reason or [DONE] terminator."""
    return "".join(f"data: {frame}\n\n" for frame in frames).encode("utf-8")


def _build_agent(
    adapter: Any,
    *,
    retry_limit: int = 1,
    retry_base_delay_ms: int = 10,
    retry_max_delay_ms: int = 5_000,
) -> tuple[Session, Agent]:
    runtime = LlmRuntime()
    runtime.register(adapter)
    registry = ToolRegistry()
    registry.register(TodoWriteTool())
    pipeline = ToolPipeline(registry, cwd=str(Path.cwd()))
    session = Session(build_session_header("s-recovery"))
    agent = Agent(
        session=session,
        llm=runtime,
        tools=registry,
        pipeline=pipeline,
        prompt=SystemPromptAssembler(include_environment=False),
        config=LoopConfig(
            model=LlmCallConfig(provider=adapter.provider, model="deepseek-flash"),
            retry_limit=retry_limit,
            retry_base_delay_ms=retry_base_delay_ms,
            retry_max_delay_ms=retry_max_delay_ms,
        ),
    )
    return session, agent


@pytest.mark.asyncio
async def test_tool_dispatch_executes_without_config_attribute_error() -> None:
    """Regression: Agent._run_tools reads self.config and pairs tool/call with tool/result."""
    session, agent = _build_agent(MockAdapter(), retry_limit=0)
    agent.set_model(LlmCallConfig(provider="mock", model="mock-echo"))
    agent.enqueue(create_user_message([TextBlock(text="run tool")]))
    await agent.run()

    types = [ev.type for ev in session.events]
    assert "tool/call" in types
    assert "tool/result" in types
    assert types.count("tool/call") == types.count("tool/result")
    turn_end = [ev for ev in session.events if ev.type == "turn/end"][-1]
    assert turn_end.data.reason.kind == "completed"


@pytest.mark.asyncio
async def test_premature_eof_returns_stream_closed_and_does_not_commit_partial_message() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_sse_truncated(
                '{"choices":[{"index":0,"delta":{"content":"Partial report"},"finish_reason":null}]}',
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        adapter = DeepSeekAdapter(api_key="k-test", client=client)
        session, agent = _build_agent(adapter, retry_limit=0)
        agent.enqueue(create_user_message([TextBlock(text="Test premature EOF")]))
        await agent.run()

        assert not any(ev.type == "assistant/message" for ev in session.events)
        attempts = [ev for ev in session.events if ev.type == "assistant/attempt"]
        assert len(attempts) == 1
        turn_end = [ev for ev in session.events if ev.type == "turn/end"][-1]
        assert turn_end.data.reason.kind == "error"
        assert turn_end.data.reason.error.code == "STREAM_CLOSED"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_empty_stop_response_returns_empty_response_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_sse_complete(
                '{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        adapter = DeepSeekAdapter(api_key="k-test", client=client)
        session, agent = _build_agent(adapter, retry_limit=0)
        agent.enqueue(create_user_message([TextBlock(text="Test empty reply")]))
        await agent.run()

        assert not any(ev.type == "assistant/message" for ev in session.events)
        attempts = [ev for ev in session.events if ev.type == "assistant/attempt"]
        assert len(attempts) == 1
        turn_end = [ev for ev in session.events if ev.type == "turn/end"][-1]
        assert turn_end.data.reason.kind == "error"
        assert turn_end.data.reason.error.code == "EMPTY_RESPONSE"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_429_honors_retry_after_preserves_request_id_and_logs_retry_events() -> None:
    call_times: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        call_times.append(time.monotonic())
        if len(call_times) == 1:
            return httpx.Response(
                429,
                json={"error": {"message": "slow down", "type": "rate_limit_error"}},
                headers={
                    "retry-after": "0.35",
                    "x-request-id": "fixture-rate",
                },
            )
        return httpx.Response(
            200,
            content=_sse_complete(
                '{"choices":[{"index":0,"delta":{"content":"Recovered"},"finish_reason":null}]}',
                '{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        adapter = DeepSeekAdapter(api_key="k-test", client=client)
        # Base delay is only 10ms so honoring Retry-After (350ms) is clearly measurable.
        session, agent = _build_agent(adapter, retry_limit=2, retry_base_delay_ms=10, retry_max_delay_ms=5_000)
        agent.enqueue(create_user_message([TextBlock(text="Test 429 retry-after")]))
        await agent.run()

        assert len(call_times) == 2
        elapsed_ms = (call_times[1] - call_times[0]) * 1000.0
        assert elapsed_ms >= 300.0

        retry_events = [ev for ev in session.events if ev.type == "llm/retry"]
        started_events = [ev for ev in session.events if ev.type == "llm/retry-started"]
        assert len(retry_events) == 1
        assert len(started_events) == 1

        retry_data = retry_events[0].data
        started_data = started_events[0].data
        assert retry_data.retryId == started_data.retryId
        assert retry_data.provider == "deepseek"
        assert retry_data.mode == "normal"
        assert retry_data.retry == 1
        assert retry_data.maxRetries == 2
        assert retry_data.delayMs == 350
        assert retry_data.failure.code == "RATE_LIMIT"
        assert retry_data.failure.status == 429
        assert retry_data.failure.providerRetryAfterMs == 350
        assert retry_data.failure.requestId == "fixture-rate"

        # Retry audit events precede the successful assistant/message and completed turn.
        assert retry_events[0].seq < started_events[0].seq
        turn_end = [ev for ev in session.events if ev.type == "turn/end"][-1]
        assert turn_end.data.reason.kind == "completed"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_content_filter_classifies_content_refused_and_accounts_cache_write_tokens() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            content=_sse_complete(
                '{"choices":[{"index":0,"delta":{"content":"Partial report"},"finish_reason":null}]}',
                '{"choices":[{"index":0,"delta":{},"finish_reason":"content_filter"}]}',
                '{"choices":[],"usage":{"prompt_tokens":70,"completion_tokens":4,"total_tokens":74,'
                '"prompt_cache_hit_tokens":20,"cache_creation_input_tokens":10}}',
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        adapter = DeepSeekAdapter(api_key="k-test", client=client)
        session, agent = _build_agent(adapter, retry_limit=2, retry_base_delay_ms=10)
        agent.enqueue(create_user_message([TextBlock(text="Test refusal")]))
        await agent.run()

        # CONTENT_REFUSED must never be retried.
        assert calls == 1
        assert not any(ev.type == "llm/retry" for ev in session.events)
        assert not any(ev.type == "assistant/message" for ev in session.events)

        turn_end = [ev for ev in session.events if ev.type == "turn/end"][-1]
        assert turn_end.data.reason.kind == "error"
        assert turn_end.data.reason.error.code == "CONTENT_REFUSED"

        attempts = [ev for ev in session.events if ev.type == "assistant/attempt"]
        assert len(attempts) == 1
        usage_records = [
            rec.chunk.usage
            for rec in attempts[0].data.stream
            if getattr(rec, "type", None) == "chunk" and getattr(rec.chunk, "type", None) == "usage"
        ]
        assert len(usage_records) == 1
        usage = usage_records[0]
        assert usage.inputTokens == 40
        assert usage.cacheReadTokens == 20
        assert usage.cacheWriteTokens == 10
        assert usage.outputTokens == 4
        assert usage.totalTokens == 74
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_overloaded_error_classifies_as_server_and_retries() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            content=_sse_complete(
                '{"error":{"type":"overloaded_error","message":"temporarily overloaded"}}',
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        adapter = DeepSeekAdapter(api_key="k-test", client=client)
        session, agent = _build_agent(adapter, retry_limit=1, retry_base_delay_ms=5)
        agent.enqueue(create_user_message([TextBlock(text="Test overloaded")]))
        await agent.run()

        assert calls == 2
        retry_events = [ev for ev in session.events if ev.type == "llm/retry"]
        assert len(retry_events) == 1
        assert retry_events[0].data.failure.code == "SERVER"
        turn_end = [ev for ev in session.events if ev.type == "turn/end"][-1]
        assert turn_end.data.reason.kind == "error"
        assert turn_end.data.reason.error.code == "SERVER"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_stop_reason_without_done_frame_returns_stream_closed() -> None:
    """Follow-up boundary 1: finish_reason arrived, but EOF occurred before [DONE]."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_sse_truncated(
                '{"choices":[{"index":0,"delta":{"content":"Final-looking report"},"finish_reason":null}]}',
                '{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        adapter = DeepSeekAdapter(api_key="k-test", client=client)
        session, agent = _build_agent(adapter, retry_limit=0)
        agent.enqueue(create_user_message([TextBlock(text="Test missing [DONE]")]))
        await agent.run()

        assert not any(ev.type == "assistant/message" for ev in session.events)
        attempts = [ev for ev in session.events if ev.type == "assistant/attempt"]
        assert len(attempts) == 1
        turn_end = [ev for ev in session.events if ev.type == "turn/end"][-1]
        assert turn_end.data.reason.kind == "error"
        assert turn_end.data.reason.error.code == "STREAM_CLOSED"
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_args", ['{"path":', "[]"])
async def test_malformed_or_non_object_tool_args_rejected_at_response_layer(bad_args: str) -> None:
    """Follow-up boundary 2: bad tool JSON / array args fail with MALFORMED_RESPONSE before tool dispatch."""
    request_count = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        frame = json.dumps(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "fixture1",
                                    "type": "function",
                                    "function": {"name": "read", "arguments": bad_args},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            }
        )
        return httpx.Response(
            200,
            content=_sse_complete(
                frame,
                '{"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}',
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        adapter = DeepSeekAdapter(api_key="k-test", client=client)
        session, agent = _build_agent(adapter, retry_limit=2, retry_base_delay_ms=5)
        agent.enqueue(create_user_message([TextBlock(text="Test malformed tool args")]))
        await agent.run()

        # Rejected at response layer: never retries, never commits assistant/message, never writes tool/call or tool/result.
        assert request_count == 1
        assert not any(ev.type == "assistant/message" for ev in session.events)
        assert not any(ev.type == "tool/call" for ev in session.events)
        assert not any(ev.type == "tool/result" for ev in session.events)
        attempts = [ev for ev in session.events if ev.type == "assistant/attempt"]
        assert len(attempts) == 1
        turn_end = [ev for ev in session.events if ev.type == "turn/end"][-1]
        assert turn_end.data.reason.kind == "error"
        assert turn_end.data.reason.error.code == "MALFORMED_RESPONSE"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_max_tokens_truncated_tool_args_still_ends_as_max_tokens() -> None:
    """Follow-up boundary 2 exception: max-tokens truncation keeps max-tokens end reason."""

    def handler(_request: httpx.Request) -> httpx.Response:
        frame = json.dumps(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "fixture1",
                                    "type": "function",
                                    "function": {"name": "read", "arguments": '{"path":'},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            }
        )
        return httpx.Response(
            200,
            content=_sse_complete(
                frame,
                '{"choices":[{"index":0,"delta":{},"finish_reason":"length"}]}',
                '{"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":3,"total_tokens":13}}',
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        adapter = DeepSeekAdapter(api_key="k-test", client=client)
        session, agent = _build_agent(adapter, retry_limit=0)
        agent.enqueue(create_user_message([TextBlock(text="Test max-tokens truncation")]))
        await agent.run()

        turn_end = [ev for ev in session.events if ev.type == "turn/end"][-1]
        assert turn_end.data.reason.kind == "max-tokens"
        assert not any(ev.type == "tool/call" for ev in session.events)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_multiline_sse_data_frame_merges_and_completes_cleanly() -> None:
    """Follow-up boundary 3: valid multi-line SSE data: frames are joined before JSON parsing."""
    raw_sse = (
        ": heartbeat comment\n"
        "\n"
        "data: {\n"
        'data:   "choices": [{"index": 0, "delta": {"content": "Multiline OK"}, "finish_reason": null}]\n'
        "data: }\n"
        "\n"
        "data: {\n"
        'data:   "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]\n'
        "data: }\n"
        "\n"
        "data: [DONE]\n"
        "\n"
    ).encode("utf-8")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=raw_sse,
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        adapter = DeepSeekAdapter(api_key="k-test", client=client)
        session, agent = _build_agent(adapter, retry_limit=0)
        agent.enqueue(create_user_message([TextBlock(text="Test multiline SSE")]))
        await agent.run()

        messages = [ev for ev in session.events if ev.type == "assistant/message"]
        assert len(messages) == 1
        assert messages[0].data.message.content[0].text == "Multiline OK"
        turn_end = [ev for ev in session.events if ev.type == "turn/end"][-1]
        assert turn_end.data.reason.kind == "completed"
    finally:
        await client.aclose()

