"""Ensure schedule wakeups and reconnect delivery preserve durable session input."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from dsh.contracts import TextBlock, TurnStartData, create_user_message
from dsh.server.app import create_app
from dsh.server.state import build_state
from dsh.server.ws import STREAM_QUEUE_LIMIT, session_stream


@pytest.mark.asyncio
async def test_startup_runs_scheduled_delivery_but_leaves_manual_input_parked(tmp_path: Path) -> None:
    original = build_state(tmp_path)
    session = original.create_session(cwd=str(tmp_path), provider="mock", model="mock-echo")
    sid = session.id
    manual = create_user_message([TextBlock(text="manual before restart")])
    scheduled = create_user_message(
        [TextBlock(text="scheduled before restart")],
        source={"kind": "schedule", "scheduleId": "fixture-schedule"},
    )
    original.agent_for(sid).enqueue(manual)
    original.agent_for(sid).enqueue(scheduled)
    await original.flush_session(session)
    await original.close_async()

    restored = build_state(tmp_path)
    app = create_app(restored)
    async with app.router.lifespan_context(app):
        await restored.wait_idle(sid, timeout=10.0)
        agent = restored.agent_for(sid)

        def prompts() -> list[str]:
            return [event.data.id for event in agent.session.events if event.type == "user/message"]

        assert prompts() == [scheduled.id]
        assert [message.id for message in agent.inbox.next_turn] == [manual.id]

        waking = create_user_message([TextBlock(text="manual after restart")])
        restored.enqueue(sid, waking)
        await restored.wait_idle(sid, timeout=10.0)
        assert prompts() == [scheduled.id, manual.id, waking.id]
        assert not agent.inbox.has_pending


@pytest.mark.asyncio
async def test_slow_websocket_receives_complete_sequence_above_queue_limit(tmp_path: Path) -> None:
    """Issue 02: pausing WebSocket writes past STREAM_QUEUE_LIMIT delivers all durable events with 0 gaps."""
    state = build_state(tmp_path)
    app = create_app(state)
    session = state.create_session(cwd=str(tmp_path), title="slow-ws")
    sid = session.id

    pause_gate = asyncio.Event()
    snapshot_sent = asyncio.Event()
    received_frames: list[dict[str, Any]] = []
    disconnect_gate = asyncio.Event()
    total_events = STREAM_QUEUE_LIMIT + 3  # 1027 events > 1024

    class _SlowWebSocket:
        def __init__(self) -> None:
            self.app = app
            self.closed = False

        async def accept(self) -> None:
            return None

        async def send_json(self, data: dict[str, Any]) -> None:
            if data.get("type") == "snapshot":
                received_frames.append(data)
                snapshot_sent.set()
                await pause_gate.wait()
                return
            received_frames.append(data)

        async def receive_text(self) -> str:
            await disconnect_gate.wait()
            raise RuntimeError("closed")

        async def close(self, code: int = 1000) -> None:
            del code
            self.closed = True

    ws = _SlowWebSocket()
    stream_task = asyncio.create_task(session_stream(ws, sid))  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(snapshot_sent.wait(), timeout=5.0)
        for idx in range(total_events):
            session.append("turn/start", TurnStartData(turn=idx + 1))

        # Resume writing and wait for all 1,027 events to arrive.
        pause_gate.set()
        for _ in range(200):
            event_frames = [f for f in received_frames if f.get("type") == "event"]
            if len(event_frames) >= total_events:
                break
            await asyncio.sleep(0.02)

        event_seqs = [int(f["event"]["seq"]) for f in received_frames if f.get("type") == "event"]
        assert len(event_seqs) == total_events
        assert event_seqs == list(range(total_events))
    finally:
        disconnect_gate.set()
        await asyncio.wait_for(stream_task, timeout=5.0)
        await state.close_async()
