"""Regression tests for DSH 0.2.2-rc.5 compaction parity (#13, #14, #15)."""

from __future__ import annotations

import asyncio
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
    ToolHistory,
    create_user_message,
)
from dsh.contracts.llm import LlmModelContext, StopFinishReason
from dsh.server.state import build_state


class _ControllableAdapter:
    """Test LLM adapter supporting delayed compaction responses and call capture."""

    provider = "testllm"
    name = "Test LLM"

    def __init__(self, *, small_window: int = 200, large_window: int = 200_000) -> None:
        self.small_window = small_window
        self.large_window = large_window
        self.compaction_gate: asyncio.Event | None = None
        self.compaction_entered: asyncio.Event = asyncio.Event()
        self.fail_compaction: bool = False
        self.captured_requests: list[GenerateOptions] = []

    def provider_info(self, provider: str) -> dict[str, Any]:
        return {"id": provider, "name": self.name}

    def list_models(self) -> list[LlmModelInfo]:
        return [
            LlmModelInfo(provider=self.provider, id="big-model", name="Big Model"),
            LlmModelInfo(provider=self.provider, id="tiny-model", name="Tiny Model"),
        ]

    def resolve_model(self, provider: str, model: str) -> LlmResolvedModelInfo:
        window = self.small_window if model == "tiny-model" else self.large_window
        return LlmResolvedModelInfo(
            provider=provider,
            id=model,
            name=model,
            context=LlmModelContext(contextWindow=window),
            defaultMaxTokens=50 if model == "tiny-model" else 4096,
        )

    async def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        self.captured_requests.append(options)
        if options.purpose == "compaction":
            self.compaction_entered.set()
            if self.compaction_gate is not None:
                await self.compaction_gate.wait()
            if self.fail_compaction:
                raise HarnessError("summarizer failed", "PROVIDER_ERROR")
            reply = "Brief summary."
        else:
            reply = "Detailed assistant answer " + ("word " * 120)

        yield BlockStartChunk(index=0, blockType="text")
        yield TextDeltaChunk(index=0, text=reply)
        yield BlockEndChunk(index=0, block=TextBlock(text=reply))
        yield FinishChunk(reason=StopFinishReason())


@pytest.mark.asyncio
async def test_13_manual_compaction_defers_new_turn_until_maintenance_exits(tmp_path: Path) -> None:
    """#13: New input arriving during compactNow() queues behind maintenance and runs after compaction/end."""
    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"
    adapter = _ControllableAdapter()
    state.llm.register(adapter)

    session = state.create_session(cwd=str(tmp_path), provider="testllm", model="big-model")
    # Seed two completed turns so compact_now has a compactable span.
    for prompt in ("First user question " + ("alpha " * 80), "Second user question " + ("beta " * 80)):
        state.enqueue(session.id, create_user_message([TextBlock(text=prompt)]))
        await state.wait_idle(session.id, timeout=5.0)

    adapter.compaction_gate = asyncio.Event()
    adapter.compaction_entered.clear()

    compact_task = asyncio.create_task(state.compact_now(session.id))
    await asyncio.wait_for(adapter.compaction_entered.wait(), timeout=5.0)

    # While compaction is mid-flight (maintenance mode), enqueue a new user prompt.
    state.enqueue(session.id, create_user_message([TextBlock(text="Arrived during compaction")]))
    await asyncio.sleep(0.05)

    # Confirm the new turn has NOT started yet!
    types_mid = [ev.type for ev in session.events]
    start_idx = max(i for i, t in enumerate(types_mid) if t == "compaction/start")
    assert "turn/start" not in types_mid[start_idx:]

    # Release compaction summary -> compaction/end must land BEFORE the deferred turn/start.
    adapter.compaction_gate.set()
    await compact_task
    await state.wait_idle(session.id, timeout=5.0)

    types_after = [ev.type for ev in session.events]
    c_start = max(i for i, t in enumerate(types_after) if t == "compaction/start")
    c_summary = max(i for i, t in enumerate(types_after) if t == "compaction/summary")
    c_end = max(i for i, t in enumerate(types_after) if t == "compaction/end")
    next_turn_start = next(i for i in range(c_start + 1, len(types_after)) if types_after[i] == "turn/start")
    assert c_start < c_summary < c_end < next_turn_start
    await state.close_async()


@pytest.mark.asyncio
async def test_14_model_switch_checks_target_window_and_rejects_with_code(tmp_path: Path) -> None:
    """#14: Switching to a smaller-window model compacts against target window or fails with MODEL_SWITCH_COMPACTION_FAILED."""
    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"
    adapter = _ControllableAdapter(small_window=200, large_window=200_000)
    state.llm.register(adapter)

    session = state.create_session(cwd=str(tmp_path), provider="testllm", model="big-model")
    state.enqueue(session.id, create_user_message([TextBlock(text="Large history " + ("token " * 150))]))
    await state.wait_idle(session.id, timeout=5.0)

    # Switching from big-model (200k) -> tiny-model (200) cannot fit; must raise MODEL_SWITCH_COMPACTION_FAILED
    # and preserve big-model on the agent and session.
    with pytest.raises(HarnessError) as exc_info:
        await state.switch_session_model(session.id, provider="testllm", model="tiny-model")
    assert exc_info.value.code == "MODEL_SWITCH_COMPACTION_FAILED"
    assert state._session_model(session) == {"provider": "testllm", "model": "big-model"}

    # Even if set_session_model() is called synchronously before a turn, Agent._run_step's
    # before_request guard checks against tiny-model BEFORE committing request/header and preserves big-model.
    state.set_session_model(session.id, provider="testllm", model="tiny-model")
    state.enqueue(session.id, create_user_message([TextBlock(text="Next prompt after sync set")]))
    await state.wait_idle(session.id, timeout=5.0)

    # No request should have been streamed to tiny-model; last turn/end carries MODEL_SWITCH_COMPACTION_FAILED.
    assert not any(req.model == "tiny-model" and req.purpose != "compaction" for req in adapter.captured_requests)
    last_end = session.last_event_of("turn/end")
    assert last_end is not None
    assert last_end.data.reason.kind == "error"
    assert last_end.data.reason.error.code == "MODEL_SWITCH_COMPACTION_FAILED"
    assert state._session_model(session) == {"provider": "testllm", "model": "big-model"}
    await state.close_async()


@pytest.mark.asyncio
async def test_15_compaction_summary_request_carries_tool_history_declarations(tmp_path: Path) -> None:
    """#15: Compaction request passes ToolHistory{tools, updates} matching 0.2.2-rc.5 session/tool-history.ts."""
    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"
    adapter = _ControllableAdapter()
    state.llm.register(adapter)

    session = state.create_session(cwd=str(tmp_path), provider="testllm", model="big-model")
    state.enqueue(session.id, create_user_message([TextBlock(text="Turn one " + ("x " * 120))]))
    await state.wait_idle(session.id, timeout=5.0)
    state.enqueue(session.id, create_user_message([TextBlock(text="Turn two " + ("y " * 120))]))
    await state.wait_idle(session.id, timeout=5.0)

    await state.compact_now(session.id)

    compaction_reqs = [req for req in adapter.captured_requests if req.purpose == "compaction"]
    assert len(compaction_reqs) == 1
    th = compaction_reqs[0].toolHistory
    assert isinstance(th, ToolHistory)
    assert len(th.tools) > 0
    assert any(t.name == "bash" for t in th.tools)
    assert th.updates == []
    await state.close_async()
