"""Regression tests for DSH 0.2.2-rc.5 subagent parity (#18, #19, #20, #21)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from dsh.contracts import (
    BlockEndChunk,
    BlockStartChunk,
    FinishChunk,
    GenerateOptions,
    HarnessError,
    LlmModelInfo,
    LlmResolvedModelInfo,
    StreamChunk,
    TextBlock,
    TextDeltaChunk,
    ToolCallBlock,
    ToolRunContext,
    create_user_message,
)
from dsh.contracts.llm import StopFinishReason, ToolCallsFinishReason
from dsh.server.state import build_state
from dsh.subagent import WaitAgentTool


class _ScriptedTwoStepAdapter:
    """Adapter that outputs DRAFT + read tool call on step 1, then FINAL on step 2."""

    provider = "scripted"
    name = "Scripted"

    def __init__(self) -> None:
        self.calls = 0

    def provider_info(self, provider: str) -> dict[str, Any]:
        return {"id": provider, "name": self.name}

    def list_models(self) -> list[LlmModelInfo]:
        return [LlmModelInfo(provider=self.provider, id="two-step", name="Two Step")]

    def resolve_model(self, provider: str, model: str) -> LlmResolvedModelInfo:
        return LlmResolvedModelInfo(provider=provider, id=model, name=model)

    async def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        self.calls += 1
        # Check whether a tool result already exists in messages -> step 2 returns FINAL.
        has_tool_result = any(
            (m.get("role") if isinstance(m, dict) else getattr(m, "role", None)) == "tool"
            for m in (options.messages or [])
        )
        if not has_tool_result:
            yield BlockStartChunk(index=0, blockType="text")
            yield TextDeltaChunk(index=0, text="DRAFT")
            yield BlockEndChunk(index=0, block=TextBlock(text="DRAFT"))
            call_block = ToolCallBlock(
                id="call_step_1",
                name="read",
                arguments=json.dumps({"path": "note.txt"}),
            )
            yield BlockStartChunk(index=1, blockType="tool-call")
            yield BlockEndChunk(index=1, block=call_block)
            yield FinishChunk(reason=ToolCallsFinishReason())
        else:
            yield BlockStartChunk(index=0, blockType="text")
            yield TextDeltaChunk(index=0, text="FINAL")
            yield BlockEndChunk(index=0, block=TextBlock(text="FINAL"))
            yield FinishChunk(reason=StopFinishReason())


@pytest.mark.asyncio
async def test_18_spawn_vs_fork_subagent_context_seeding(tmp_path: Path) -> None:
    """#18: spawn starts empty; fork captures parent's completed-turn prefix ONCE at creation."""
    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"

    parent = state.create_session(cwd=str(tmp_path), provider="mock", model="mock-echo")
    state.enqueue(parent.id, create_user_message([TextBlock(text="Parent turn 1 secret fact: 42")]))
    await state.wait_idle(parent.id, timeout=5.0)
    parent_t1_end = parent.last_event_of("turn/end")
    assert parent_t1_end is not None

    # Spawn mode: empty seed (isSeeded=False)
    spawned = await state.subagents.invoke(parent.id, "Check spawn", role="spawn-worker", mode="spawn")
    await state.subagents.wait_agent(parent.id, spawned.id, timeout_seconds=10.0)
    spawned_session = state.session(spawned.sessionId or spawned.id)
    assert spawned_session.header.isSeeded is False
    assert not any(ev.type == "session/end-seed" for ev in spawned_session.events)

    # Fork mode: seeded once with parent's completed-turn prefix + session/end-seed
    forked = await state.subagents.invoke(parent.id, "Check fork", role="fork-worker", mode="fork")
    await state.subagents.wait_agent(parent.id, forked.id, timeout_seconds=10.0)
    forked_session = state.session(forked.sessionId or forked.id)
    assert forked_session.header.isSeeded is True
    seed_idx = next(i for i, ev in enumerate(forked_session.events) if ev.type == "session/end-seed")
    assert seed_idx == parent_t1_end.seq + 1
    assert forked_session.events[seed_idx].time == parent_t1_end.time
    # Original timestamps preserved in seed
    assert [ev.time for ev in forked_session.events[:seed_idx]] == [
        ev.time for ev in parent.events[:seed_idx]
    ]

    # Parent runs turn 2; continuing the forked child must NOT re-snapshot parent's turn 2.
    state.enqueue(parent.id, create_user_message([TextBlock(text="Parent turn 2 later fact: 99")]))
    await state.wait_idle(parent.id, timeout=5.0)
    await state.subagents.send_message(parent.id, forked.id, "Follow-up to forked child")
    await state.subagents.wait_agent(parent.id, forked.id, timeout_seconds=10.0)
    child_text_all = "\n".join(str(ev.data) for ev in forked_session.events)
    assert "Parent turn 1 secret fact: 42" in child_text_all
    assert "Parent turn 2 later fact: 99" not in child_text_all
    await state.close_async()


@pytest.mark.asyncio
async def test_19_subagent_cold_restore_after_restart_allows_continuation(tmp_path: Path) -> None:
    """#19: After rebuilding AppState from the same home dir, parent can still send_message to child."""
    home = tmp_path / "home"
    state1 = build_state(home=home)
    state1.permissions.default_preset = "danger-full-access"

    parent = state1.create_session(cwd=str(tmp_path), provider="mock", model="mock-echo")
    child = await state1.subagents.invoke(parent.id, "Initial delegated task", role="researcher")
    settled1 = await state1.subagents.wait_agent(parent.id, child.id, timeout_seconds=10.0)
    assert settled1.status == "completed"
    child_id = settled1.sessionId or settled1.id
    await state1.close_async()

    # Cold restart: brand-new AppState over the same home directory (empty in-memory _by_parent)
    state2 = build_state(home=home)
    state2.permissions.default_preset = "danger-full-access"
    assert state2.subagents.list(parent.id) == []  # not in memory yet
    assert any(item["id"] == child_id for item in state2.list_subagents(parent.id))

    # Sending a follow-up message must cold-restore the child and run turn 2 (NOT SUBAGENT_NOT_FOUND!)
    entry = await state2.subagents.send_message(parent.id, child_id, "Second turn after restart")
    assert entry["content"] == "Second turn after restart"
    settled2 = await state2.subagents.wait_agent(parent.id, child_id, timeout_seconds=10.0)
    assert settled2.status == "completed"
    assert settled2.turnCount == 2

    reloaded_child = state2.session(child_id)
    turn_starts = [ev for ev in reloaded_child.events if ev.type == "turn/start"]
    assert len(turn_starts) == 2
    await state2.close_async()


@pytest.mark.asyncio
async def test_20_subagent_final_output_returns_only_last_non_empty_assistant_message(tmp_path: Path) -> None:
    """#20: Two-step child (DRAFT + tool call -> FINAL) returns 'FINAL', never 'DRAFT\\n\\nFINAL'."""
    (tmp_path / "note.txt").write_text("hello from note", encoding="utf-8")
    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"
    state.llm.register(_ScriptedTwoStepAdapter())

    parent = state.create_session(cwd=str(tmp_path), provider="scripted", model="two-step")
    child = await state.subagents.invoke(parent.id, "Read note and summarize", role="reader")
    settled = await state.subagents.wait_agent(parent.id, child.id, timeout_seconds=10.0)

    assert settled.status == "completed"
    assert settled.result == "FINAL"
    await state.close_async()


@pytest.mark.asyncio
async def test_21_wait_agent_waits_for_caller_next_step_inbox(tmp_path: Path) -> None:
    """#21: wait_agent takes optional timeout_ms, wakes on caller's next-step inbox, returns {timedOut}."""
    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"

    parent = state.create_session(cwd=str(tmp_path), provider="mock", model="mock-echo")
    parent_agent = state.agent_for(parent.id)

    # Tool schema matches 0.2.2-rc.5 (no agentId required; optional timeout_ms)
    registered_wait = state.registry.resolve("wait_agent")
    assert registered_wait is not None
    assert "agentId" not in (registered_wait.parameters.get("properties") or {})
    assert "timeout_ms" in (registered_wait.parameters.get("properties") or {})

    # Out-of-range timeout_ms rejects with WAIT_INVALID_TIMEOUT
    bad_ctx = ToolRunContext(
        call_id="wait_bad",
        name="wait_agent",
        arguments={"timeout_ms": 5},
        session_id=parent.id,
        cwd=str(tmp_path),
    )
    with pytest.raises(HarnessError) as exc_info:
        await registered_wait.execute({"timeout_ms": 5}, bad_ctx)
    assert exc_info.value.code == "WAIT_INVALID_TIMEOUT"

    # Fast-timeout instance for deterministic timeout + wake verification
    wait_tool = WaitAgentTool(state.subagents, agent_resolver=state.agent_for, min_timeout_ms=50)

    # 1. Empty inbox times out -> {"timedOut": True}
    ctx_timeout = ToolRunContext(
        call_id="wait_1",
        name="wait_agent",
        arguments={"timeout_ms": 80},
        session_id=parent.id,
        cwd=str(tmp_path),
    )
    res_timeout = await wait_tool.execute({"timeout_ms": 80}, ctx_timeout)
    assert res_timeout == {"timedOut": True}

    # 2. User steering / next-step input arriving mid-wait immediately wakes -> {"timedOut": False}
    ctx_wake = ToolRunContext(
        call_id="wait_2",
        name="wait_agent",
        arguments={"timeout_ms": 2000},
        session_id=parent.id,
        cwd=str(tmp_path),
    )
    wait_task = asyncio.create_task(wait_tool.execute({"timeout_ms": 2000}, ctx_wake))
    await asyncio.sleep(0.03)
    parent_agent.enqueue_step(create_user_message([TextBlock(text="User steering mid-wait")]))
    res_wake = await asyncio.wait_for(wait_task, timeout=1.0)
    assert res_wake == {"timedOut": False}

    # Drain steering message and verify child subagent settlement also wakes wait_agent!
    parent_agent.inbox.clear()
    ctx_child_wake = ToolRunContext(
        call_id="wait_3",
        name="wait_agent",
        arguments={"timeout_ms": 5000},
        session_id=parent.id,
        cwd=str(tmp_path),
    )
    wait_child_task = asyncio.create_task(wait_tool.execute({"timeout_ms": 5000}, ctx_child_wake))
    await state.subagents.invoke(parent.id, "Background worker", role="bg")
    res_child_wake = await asyncio.wait_for(wait_child_task, timeout=5.0)
    assert res_child_wake == {"timedOut": False}
    assert any(
        getattr(m.source, "kind", None) == "subagent-settled"
        for m in parent_agent.inbox.next_step
    )
    await state.close_async()
