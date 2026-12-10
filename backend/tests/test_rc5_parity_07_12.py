"""Deterministic regression tests for DSH 0.2.2-rc.5 parity items 07-12.

Covers:
    07 - Mid-conversation system-prompt updates (in-history vs snapshot overwrite
         and session latest-system comparison).
    08 - DeepSeek reasoningEffort validation, model metadata, and request payload
         (``thinking`` + ``output_config.effort``).
    09 - Stream cancellation settlement (``assistant/message{interrupted:true}``
         when retainable text/reasoning arrived, else ``assistant/attempt``).
    10 - Turn continuation after tools, ``next-step`` queue & ``turn-stopping``
         hooks, sticky ``max-tokens``, and explicit ``max_steps`` blocking.
    11 - Resumed-agent ``request/header`` accounting (``resume``, ``series``,
         ``startsSeries``).
    12 - Pre-send tool-call / tool-result pairing validation across adapters.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from dsh.contracts.errors import HarnessError
from dsh.contracts.events import ReplaceSurfaceOp
from dsh.contracts.llm import (
    BlockEndChunk,
    BlockStartChunk,
    FinishChunk,
    GenerateOptions,
    LlmCallConfig,
    LlmModelContext,
    LlmResolvedModelInfo,
    MaxTokensFinishReason,
    StopFinishReason,
    StreamChunk,
    TextDeltaChunk,
    TokenUsage,
    ToolCallDeltaChunk,
    ToolCallsFinishReason,
    ToolSchema,
    UsageChunk,
)
from dsh.contracts.messages import (
    TextBlock,
    ToolCallBlock,
    create_assistant_message,
    create_system_message,
    create_tool_result_message,
    create_user_message,
)
from dsh.contracts.tools import ToolExecutionSuccess
from dsh.core.agent import Agent, LoopConfig
from dsh.core.session import Session, build_session_header
from dsh.core.system_prompt import SystemPromptAssembler
from dsh.llm.deepseek import DeepSeekAdapter
from dsh.llm.multi_provider import AnthropicAdapter, OpenAICompatibleAdapter
from dsh.llm.translate import project


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeTools:
    def __init__(self, schemas: Sequence[ToolSchema] = ()) -> None:
        self._schemas = list(schemas)

    def schemas(self) -> list[ToolSchema]:
        return list(self._schemas)


class _FakePipeline:
    def __init__(self, output: str = "tool ok") -> None:
        self._output = output
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> ToolExecutionSuccess:
        self.calls.append(kwargs)
        return ToolExecutionSuccess(content=[TextBlock(text=self._output)])


class _ScriptedLlm:
    def __init__(self, scripts: Sequence[Sequence[StreamChunk]]) -> None:
        self._scripts = [list(s) for s in scripts]
        self._index = 0
        self.requests: list[GenerateOptions] = []

    def resolve_model(self, provider: str, model: str) -> LlmResolvedModelInfo:
        return LlmResolvedModelInfo(
            provider=provider,
            id=model,
            name=model,
            context=LlmModelContext(contextWindow=128_000),
            systemPromptUpdate="in-history" if model == "deepseek-flash" else None,
        )

    async def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        self.requests.append(options)
        idx = min(self._index, len(self._scripts) - 1)
        self._index += 1
        for chunk in self._scripts[idx]:
            yield chunk


def _text_chunks(text: str, *, max_tokens: bool = False) -> list[StreamChunk]:
    reason = MaxTokensFinishReason() if max_tokens else StopFinishReason()
    return [
        BlockStartChunk(index=0, blockType="text"),
        TextDeltaChunk(index=0, text=text),
        BlockEndChunk(index=0, block=TextBlock(text=text)),
        UsageChunk(usage=TokenUsage(inputTokens=10, outputTokens=5, totalTokens=15)),
        FinishChunk(reason=reason),
    ]


def _tool_chunks(call_id: str = "call-1", name: str = "sample", args: str = "{}") -> list[StreamChunk]:
    return [
        BlockStartChunk(index=0, blockType="tool-call"),
        ToolCallDeltaChunk(index=0, id=call_id, name=name, argumentsDelta=args),
        BlockEndChunk(index=0, block=ToolCallBlock(id=call_id, name=name, arguments=args)),
        UsageChunk(usage=TokenUsage(inputTokens=10, outputTokens=5, totalTokens=15)),
        FinishChunk(reason=ToolCallsFinishReason()),
    ]


# ---------------------------------------------------------------------------
# 07: Mid-conversation system-prompt updates
# ---------------------------------------------------------------------------


def test_07_in_history_system_update_preserves_history_position() -> None:
    history = [
        create_system_message("System A"),
        create_user_message([TextBlock(text="User 1")]),
        create_assistant_message([TextBlock(text="Assistant 1")], "deepseek", "deepseek-flash"),
        create_system_message("System B"),
        create_user_message([TextBlock(text="User 2")]),
    ]
    adapter = DeepSeekAdapter(api_key="test-key")
    body = adapter._request_body(
        GenerateOptions(provider="deepseek", model="deepseek-flash", messages=history)
    )
    assert body["messages"] == [
        {"role": "system", "content": "System A"},
        {"role": "user", "content": "User 1"},
        {"role": "assistant", "content": "Assistant 1"},
        {"role": "user", "content": "User 2"},
        {"role": "system", "content": "System B"},
    ]


def test_07_snapshot_mode_uses_latest_system_snapshot_without_concatenation() -> None:
    history = [
        create_system_message("System A"),
        create_user_message([TextBlock(text="User 1")]),
        create_assistant_message([TextBlock(text="Assistant 1")], "deepseek", "deepseek-v4-pro"),
        create_system_message("System B"),
        create_user_message([TextBlock(text="User 2")]),
    ]
    adapter = DeepSeekAdapter(api_key="test-key")
    body = adapter._request_body(
        GenerateOptions(provider="deepseek", model="deepseek-v4-pro", messages=history)
    )
    assert body["messages"] == [
        {"role": "system", "content": "System B"},
        {"role": "user", "content": "User 1"},
        {"role": "assistant", "content": "Assistant 1"},
        {"role": "user", "content": "User 2"},
    ]


def test_07_invalid_in_history_system_updates_rejected() -> None:
    history_empty = [
        create_system_message("System A"),
        create_user_message([TextBlock(text="User 1")]),
        create_system_message(""),
    ]
    with pytest.raises(HarnessError) as exc_empty:
        project(history_empty, system_prompt_update="in-history")
    assert exc_empty.value.code == "UNSUPPORTED_CONTENT"

    history_after_assistant = [
        create_system_message("System A"),
        create_user_message([TextBlock(text="User 1")]),
        create_assistant_message([TextBlock(text="Assistant 1")], "deepseek", "deepseek-flash"),
        create_system_message("System B"),
    ]
    with pytest.raises(HarnessError) as exc_pos:
        project(history_after_assistant, system_prompt_update="in-history")
    assert exc_pos.value.code == "UNSUPPORTED_CONTENT"


async def test_07_dynamic_prompt_change_does_not_repeat_on_later_turns() -> None:
    phase = {"extra": "Rule V1"}
    session = Session(build_session_header("s-07-dyn"))
    llm = _ScriptedLlm([_text_chunks("r1"), _text_chunks("r2"), _text_chunks("r3")])
    agent = Agent(
        session=session,
        llm=llm,  # type: ignore[arg-type]
        tools=_FakeTools(),  # type: ignore[arg-type]
        pipeline=_FakePipeline(),  # type: ignore[arg-type]
        prompt=SystemPromptAssembler(include_environment=False),
        config=LoopConfig(model=LlmCallConfig(provider="deepseek", model="deepseek-flash")),
        dynamic_prompt_provider=lambda _s: [phase["extra"]],
    )
    agent.enqueue(create_user_message([TextBlock(text="t1")]))
    await agent.run()
    assert [e.type for e in session.events].count("system/message") == 1

    phase["extra"] = "Rule V2"
    agent.enqueue(create_user_message([TextBlock(text="t2")]))
    await agent.run()
    assert [e.type for e in session.events].count("system/message") == 2

    # Unchanged on turn 3 must not re-append Rule V2 again.
    agent.enqueue(create_user_message([TextBlock(text="t3")]))
    await agent.run()
    assert [e.type for e in session.events].count("system/message") == 2


def test_07_multi_provider_overwrites_system_snapshot() -> None:
    history = [
        create_system_message("System A"),
        create_user_message([TextBlock(text="User 1")]),
        create_assistant_message([TextBlock(text="Assistant 1")], "openai", "gpt-4o"),
        create_system_message("System B"),
        create_user_message([TextBlock(text="User 2")]),
    ]
    oa = OpenAICompatibleAdapter("openai", "OpenAI", "https://api.openai.com/v1", api_key="k")
    oa_body = oa.build_request_body(GenerateOptions(provider="openai", model="gpt-4o", messages=history))
    assert oa_body["messages"][0] == {"role": "system", "content": "System B"}

    anth = AnthropicAdapter("anthropic", "Anthropic", api_key="k")
    anth_body = anth.build_request_body(GenerateOptions(provider="anthropic", model="claude", messages=history))
    assert anth_body["system"] == "System B"


# ---------------------------------------------------------------------------
# 08: DeepSeek reasoningEffort serialization and validation
# ---------------------------------------------------------------------------


def test_08_deepseek_reasoning_effort_produces_distinct_request_bodies() -> None:
    adapter = DeepSeekAdapter(api_key="test-key")
    base_messages = [create_user_message([TextBlock(text="hello")])]

    body_off = adapter._request_body(
        GenerateOptions(provider="deepseek", model="deepseek-flash", messages=base_messages, reasoningEffort="off")
    )
    body_low = adapter._request_body(
        GenerateOptions(provider="deepseek", model="deepseek-flash", messages=base_messages, reasoningEffort="low")
    )
    body_high = adapter._request_body(
        GenerateOptions(provider="deepseek", model="deepseek-flash", messages=base_messages, reasoningEffort="high")
    )
    body_max = adapter._request_body(
        GenerateOptions(provider="deepseek", model="deepseek-flash", messages=base_messages, reasoningEffort="max")
    )
    body_default = adapter._request_body(
        GenerateOptions(provider="deepseek", model="deepseek-flash", messages=base_messages)
    )

    assert body_off["thinking"] == {"type": "disabled"}
    assert "output_config" not in body_off
    assert body_low["thinking"] == {"type": "enabled"}
    assert body_low["output_config"] == {"effort": "low"}
    assert body_high["thinking"] == {"type": "enabled"}
    assert body_high["output_config"] == {"effort": "high"}
    assert body_max["thinking"] == {"type": "enabled"}
    assert body_max["output_config"] == {"effort": "max"}
    assert body_default == body_high
    assert body_off != body_high


def test_08_deepseek_reasoning_effort_validation_and_model_info() -> None:
    adapter = DeepSeekAdapter(api_key="test-key")
    msgs = [create_user_message([TextBlock(text="hello")])]

    with pytest.raises(HarnessError) as exc_bad:
        adapter._request_body(
            GenerateOptions(provider="deepseek", model="deepseek-flash", messages=msgs, reasoningEffort="extreme")
        )
    assert exc_bad.value.code == "UNSUPPORTED_REASONING_EFFORT"

    disabled_adapter = DeepSeekAdapter(api_key="test-key", default_thinking="disabled")
    disabled_default = disabled_adapter._request_body(
        GenerateOptions(provider="deepseek", model="deepseek-flash", messages=msgs)
    )
    assert disabled_default["thinking"] == {"type": "disabled"}
    assert "output_config" not in disabled_default

    with pytest.raises(HarnessError) as exc_disabled:
        disabled_adapter._request_body(
            GenerateOptions(provider="deepseek", model="deepseek-flash", messages=msgs, reasoningEffort="high")
        )
    assert exc_disabled.value.code == "UNSUPPORTED_REASONING_EFFORT"

    with pytest.raises(ValueError):
        DeepSeekAdapter(api_key="test-key", default_thinking="disabled", default_reasoning_effort="high")

    info = adapter.resolve_model("deepseek", "deepseek-flash")
    assert info.systemPromptUpdate == "in-history"
    assert info.reasoning is not None
    assert [e.id for e in info.reasoning.efforts] == ["off", "low", "high", "max"]
    assert info.reasoning.defaultEffort == "high"

    disabled_info = disabled_adapter.resolve_model("deepseek", "deepseek-flash")
    assert disabled_info.reasoning is not None
    assert [e.id for e in disabled_info.reasoning.efforts] == ["off"]
    assert disabled_info.reasoning.defaultEffort == "off"


@pytest.mark.asyncio
async def test_08_reasoning_effort_end_to_end_session_api_and_request_header(tmp_path: Path) -> None:
    """08 parity: PATCH /sessions/{id}/model, POST /sessions, PUT /settings persist and emit reasoningEffort."""
    from fastapi.testclient import TestClient

    from dsh.server.app import create_app
    from dsh.server.state import build_state

    state = build_state(home=tmp_path / "home")
    app = create_app(state)
    client = TestClient(app)

    # 1. Create session with explicit reasoningEffort
    created = client.post(
        "/api/sessions",
        json={"cwd": str(tmp_path), "provider": "mock", "model": "mock-echo", "reasoningEffort": "off"},
    )
    assert created.status_code == 200
    snap = created.json()["session"]
    sid = snap["header"]["id"]
    assert snap["model"] == {"provider": "mock", "model": "mock-echo", "reasoningEffort": "off"}
    assert state.agent_for(sid).current_model().reasoningEffort == "off"

    # 2. PATCH /api/sessions/{id}/model switches reasoningEffort and updates active model config
    r_high = client.patch(
        f"/api/sessions/{sid}/model",
        json={"provider": "mock", "model": "mock-echo", "reasoningEffort": "high"},
    )
    assert r_high.status_code == 200
    assert r_high.json() == {"provider": "mock", "model": "mock-echo", "reasoningEffort": "high"}
    assert client.get(f"/api/sessions/{sid}").json()["model"] == {
        "provider": "mock",
        "model": "mock-echo",
        "reasoningEffort": "high",
    }
    assert state.agent_for(sid).current_model().reasoningEffort == "high"

    # Run a turn and verify request/header logs reasoningEffort="high"
    agent = state.agent_for(sid)
    agent.enqueue(create_user_message([TextBlock(text="check high effort")]))
    await agent.run()
    headers = [ev for ev in state.session(sid).events if ev.type == "request/header"]
    assert headers[-1].data.header.config["reasoningEffort"] == "high"

    # Switch to "off" and run a second turn -> new request/header logs reasoningEffort="off"
    r_off = client.patch(
        f"/api/sessions/{sid}/model",
        json={"provider": "mock", "model": "mock-echo", "reasoningEffort": "off"},
    )
    assert r_off.status_code == 200
    assert r_off.json() == {"provider": "mock", "model": "mock-echo", "reasoningEffort": "off"}
    agent.enqueue(create_user_message([TextBlock(text="check off effort")]))
    await agent.run()
    headers_after = [ev for ev in state.session(sid).events if ev.type == "request/header"]
    assert headers_after[-1].data.header.config["reasoningEffort"] == "off"

    # 3. Reloading the session from disk restores reasoningEffort from request/header
    state._agents.pop(sid, None)
    state.loop.forget(sid)
    assert state._session_model(state.session(sid)) == {
        "provider": "mock",
        "model": "mock-echo",
        "reasoningEffort": "off",
    }

    # 4. DeepSeek model validates reasoningEffort against adapter-owned efforts (off/low/high/max)
    r_ds_max = client.patch(
        f"/api/sessions/{sid}/model",
        json={"provider": "deepseek", "model": "deepseek-flash", "reasoningEffort": "max"},
    )
    assert r_ds_max.status_code == 200
    assert r_ds_max.json() == {
        "provider": "deepseek",
        "model": "deepseek-flash",
        "reasoningEffort": "max",
    }

    r_ds_bad = client.patch(
        f"/api/sessions/{sid}/model",
        json={"provider": "deepseek", "model": "deepseek-flash", "reasoningEffort": "medium"},
    )
    assert r_ds_bad.status_code == 400
    assert r_ds_bad.json()["error"]["code"] == "UNSUPPORTED_REASONING_EFFORT"
    # Previous selection remains untouched after rejection
    assert client.get(f"/api/sessions/{sid}").json()["model"] == {
        "provider": "deepseek",
        "model": "deepseek-flash",
        "reasoningEffort": "max",
    }

    # 5. PUT /api/settings persists default reasoningEffort for subsequent sessions
    put_res = client.put(
        "/api/settings",
        json={"provider": "deepseek", "model": "deepseek-flash", "reasoningEffort": "low"},
    )
    assert put_res.status_code == 200
    assert put_res.json()["reasoningEffort"] == "low"
    s2 = client.post("/api/sessions", json={"cwd": str(tmp_path)}).json()["session"]
    assert s2["model"] == {
        "provider": "deepseek",
        "model": "deepseek-flash",
        "reasoningEffort": "low",
    }
    await state.close_async()


# ---------------------------------------------------------------------------
# 09: Stream abort settlement preserves partial visible output
# ---------------------------------------------------------------------------


async def test_09_cancel_after_text_commits_interrupted_assistant_message() -> None:
    delivered = asyncio.Event()
    gate = asyncio.Event()

    class _InterruptibleLlm:
        async def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
            yield BlockStartChunk(index=0, blockType="text")
            yield TextDeltaChunk(index=0, text="already visible text")
            delivered.set()
            await gate.wait()

    session = Session(build_session_header("s-09-text"))
    agent = Agent(
        session=session,
        llm=_InterruptibleLlm(),  # type: ignore[arg-type]
        tools=_FakeTools(),  # type: ignore[arg-type]
        pipeline=_FakePipeline(),  # type: ignore[arg-type]
        prompt=SystemPromptAssembler(include_environment=False),
        config=LoopConfig(),
    )
    agent.enqueue(create_user_message([TextBlock(text="write something")]))
    task = asyncio.create_task(agent.run())
    await asyncio.wait_for(delivered.wait(), timeout=2)
    agent.cancel()
    gate.set()
    await asyncio.wait_for(task, timeout=2)

    msg_event = session.last_event_of("assistant/message")
    assert msg_event is not None
    assert msg_event.data.interrupted is True
    assert msg_event.data.message.content == [TextBlock(text="already visible text")]
    assert session.last_event_of("assistant/attempt") is None
    turn_end = session.last_event_of("turn/end")
    assert turn_end is not None and turn_end.data.reason.kind == "aborted"

    # Rebuilding conversation history from the session log keeps the partial text.
    derived = session.derive_messages()
    assert derived[-1].role == "assistant"
    assert derived[-1].content[0].text == "already visible text"


async def test_09_cancel_with_only_partial_tool_call_commits_attempt_not_message() -> None:
    delivered = asyncio.Event()
    gate = asyncio.Event()

    class _PartialToolLlm:
        async def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
            yield BlockStartChunk(index=0, blockType="tool-call")
            yield ToolCallDeltaChunk(index=0, id="call-partial", name="bash", argumentsDelta='{"cmd":')
            delivered.set()
            await gate.wait()

    session = Session(build_session_header("s-09-tool"))
    agent = Agent(
        session=session,
        llm=_PartialToolLlm(),  # type: ignore[arg-type]
        tools=_FakeTools(),  # type: ignore[arg-type]
        pipeline=_FakePipeline(),  # type: ignore[arg-type]
        prompt=SystemPromptAssembler(include_environment=False),
        config=LoopConfig(),
    )
    agent.enqueue(create_user_message([TextBlock(text="run tool")]))
    task = asyncio.create_task(agent.run())
    await asyncio.wait_for(delivered.wait(), timeout=2)
    agent.cancel()
    gate.set()
    await asyncio.wait_for(task, timeout=2)

    assert session.last_event_of("assistant/message") is None
    attempt_event = session.last_event_of("assistant/attempt")
    assert attempt_event is not None
    assert attempt_event.data.stream
    turn_end = session.last_event_of("turn/end")
    assert turn_end is not None and turn_end.data.reason.kind == "aborted"


# ---------------------------------------------------------------------------
# 10: Tool completion, step ceiling, next-step queue, and turn-stopping hook
# ---------------------------------------------------------------------------


async def test_10_max_steps_blocks_instead_of_marking_completed_after_tool() -> None:
    session = Session(build_session_header("s-10-max"))
    llm = _ScriptedLlm([_tool_chunks("call-1", "sample"), _text_chunks("should not run")])
    agent = Agent(
        session=session,
        llm=llm,  # type: ignore[arg-type]
        tools=_FakeTools([ToolSchema(name="sample", description="demo", parameters={"type": "object"})]),  # type: ignore[arg-type]
        pipeline=_FakePipeline("tool output"),  # type: ignore[arg-type]
        prompt=SystemPromptAssembler(include_environment=False),
        config=LoopConfig(max_steps=1),
    )
    agent.enqueue(create_user_message([TextBlock(text="run sample")]))
    await agent.run()

    turn_end = session.last_event_of("turn/end")
    assert turn_end is not None
    assert turn_end.data.reason.kind == "blocked"
    assert len(llm.requests) == 1


async def test_10_turn_stopping_hook_continues_turn_and_preserves_sticky_max_tokens() -> None:
    session = Session(build_session_header("s-10-hook"))
    llm = _ScriptedLlm([_text_chunks("part 1", max_tokens=True), _text_chunks("part 2")])
    fired: list[int] = []

    agent = Agent(
        session=session,
        llm=llm,  # type: ignore[arg-type]
        tools=_FakeTools(),  # type: ignore[arg-type]
        pipeline=_FakePipeline(),  # type: ignore[arg-type]
        prompt=SystemPromptAssembler(include_environment=False),
        config=LoopConfig(),
    )

    async def on_stopping(turn: int, _signal: asyncio.Event) -> None:
        fired.append(turn)
        if len(fired) == 1:
            agent.enqueue_step(create_user_message([TextBlock(text="continue please")]))

    agent.on_turn_stopping(on_stopping)
    agent.enqueue(create_user_message([TextBlock(text="start")]))
    await agent.run()

    assert fired == [1, 1]
    assert len(llm.requests) == 2
    # Sticky max-tokens: step 2 completed normally, but turn/end remains max-tokens.
    turn_end = session.last_event_of("turn/end")
    assert turn_end is not None
    assert turn_end.data.reason.kind == "max-tokens"


# ---------------------------------------------------------------------------
# 11: Resumed-agent request/header accounting and series marking
# ---------------------------------------------------------------------------


async def test_11_resumed_agent_logs_resume_header_and_series_after_replace() -> None:
    session = Session(build_session_header("s-11-resume"))
    llm1 = _ScriptedLlm([_text_chunks("first reply")])
    agent1 = Agent(
        session=session,
        llm=llm1,  # type: ignore[arg-type]
        tools=_FakeTools(),  # type: ignore[arg-type]
        pipeline=_FakePipeline(),  # type: ignore[arg-type]
        prompt=SystemPromptAssembler(include_environment=False),
        config=LoopConfig(model=LlmCallConfig(provider="deepseek", model="deepseek-flash")),
    )
    agent1.enqueue(create_user_message([TextBlock(text="turn 1")]))
    await agent1.run()

    headers_after_1 = [e for e in session.events if e.type == "request/header"]
    assert len(headers_after_1) == 1
    assert headers_after_1[0].data.reason == "initial"
    assert headers_after_1[0].data.startsSeries is None

    # Create a brand new Agent over the same persisted Session (resume).
    llm2 = _ScriptedLlm([_text_chunks("second reply"), _text_chunks("third reply")])
    agent2 = Agent(
        session=session,
        llm=llm2,  # type: ignore[arg-type]
        tools=_FakeTools(),  # type: ignore[arg-type]
        pipeline=_FakePipeline(),  # type: ignore[arg-type]
        prompt=SystemPromptAssembler(include_environment=False),
        config=LoopConfig(model=LlmCallConfig(provider="deepseek", model="deepseek-flash")),
    )
    agent2.enqueue(create_user_message([TextBlock(text="turn 2")]))
    await agent2.run()

    headers_after_2 = [e for e in session.events if e.type == "request/header"]
    assert len(headers_after_2) == 2
    assert headers_after_2[1].data.reason == "resume"
    assert headers_after_2[1].data.startsSeries is None

    # Simulate a compaction replacement advancing surface.content_generation.
    nodes = session.surface.nodes
    replace_target = nodes[1]  # first user message
    session.append(
        "user/message",
        create_user_message([TextBlock(text="compacted summary")]),
        surface_op=ReplaceSurfaceOp(startSeq=replace_target, endSeq=replace_target),
        source_event_seqs=[replace_target],
    )
    agent2.enqueue(create_user_message([TextBlock(text="turn 3")]))
    await agent2.run()

    headers_after_3 = [e for e in session.events if e.type == "request/header"]
    assert len(headers_after_3) == 3
    assert headers_after_3[2].data.reason == "series"


# ---------------------------------------------------------------------------
# 12: Pre-send tool-call / tool-result pairing validation
# ---------------------------------------------------------------------------


def test_12_deepseek_rejects_all_invalid_tool_pairings() -> None:
    adapter = DeepSeekAdapter(api_key="test-key")
    user = create_user_message([TextBlock(text="hi")])

    # 1. Trailing unresolved tool call.
    trailing = [
        user,
        create_assistant_message(
            [ToolCallBlock(id="pending", name="sample", arguments="{}")],
            "deepseek",
            "deepseek-flash",
        ),
    ]
    with pytest.raises(HarnessError) as exc1:
        adapter._request_body(GenerateOptions(provider="deepseek", model="deepseek-flash", messages=trailing))
    assert exc1.value.code == "INVALID_REQUEST"

    # 2. Duplicate tool call id in one assistant message.
    duplicate = [
        user,
        create_assistant_message(
            [
                ToolCallBlock(id="dup", name="sample", arguments="{}"),
                ToolCallBlock(id="dup", name="sample", arguments="{}"),
            ],
            "deepseek",
            "deepseek-flash",
        ),
        create_tool_result_message("dup", [TextBlock(text="ok")], False),
    ]
    with pytest.raises(HarnessError) as exc2:
        adapter._request_body(GenerateOptions(provider="deepseek", model="deepseek-flash", messages=duplicate))
    assert exc2.value.code == "INVALID_REQUEST"

    # 3. Tool result with no matching call.
    orphan = [user, create_tool_result_message("ghost", [TextBlock(text="ok")], False)]
    with pytest.raises(HarnessError) as exc3:
        adapter._request_body(GenerateOptions(provider="deepseek", model="deepseek-flash", messages=orphan))
    assert exc3.value.code == "INVALID_REQUEST"

    # 4. Partial tool results followed by a user message.
    partial = [
        user,
        create_assistant_message(
            [
                ToolCallBlock(id="c1", name="sample", arguments="{}"),
                ToolCallBlock(id="c2", name="sample", arguments="{}"),
            ],
            "deepseek",
            "deepseek-flash",
        ),
        create_tool_result_message("c1", [TextBlock(text="ok1")], False),
        create_user_message([TextBlock(text="interrupting user")]),
    ]
    with pytest.raises(HarnessError) as exc4:
        adapter._request_body(GenerateOptions(provider="deepseek", model="deepseek-flash", messages=partial))
    assert exc4.value.code == "INVALID_REQUEST"


def test_12_multi_provider_adapters_also_reject_unresolved_tool_calls() -> None:
    trailing = [
        create_user_message([TextBlock(text="hi")]),
        create_assistant_message(
            [ToolCallBlock(id="pending", name="sample", arguments="{}")],
            "openai",
            "gpt-4o",
        ),
    ]
    oa = OpenAICompatibleAdapter("openai", "OpenAI", "https://api.openai.com/v1", api_key="k")
    with pytest.raises(HarnessError) as exc_oa:
        oa.build_request_body(GenerateOptions(provider="openai", model="gpt-4o", messages=trailing))
    assert exc_oa.value.code == "INVALID_REQUEST"

    anth = AnthropicAdapter("anthropic", "Anthropic", api_key="k")
    with pytest.raises(HarnessError) as exc_anth:
        anth.build_request_body(GenerateOptions(provider="anthropic", model="claude", messages=trailing))
    assert exc_anth.value.code == "INVALID_REQUEST"
