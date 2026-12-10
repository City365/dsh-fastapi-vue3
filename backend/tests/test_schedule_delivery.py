"""Regression tests for Stage 6: real schedule delivery into existing & new sessions."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from dsh.schedule import ScheduleManager
from dsh.server.state import build_state


@pytest.mark.asyncio
async def test_schedule_without_callback_never_fakes_completion(tmp_path: Path) -> None:
    mgr = ScheduleManager(tmp_path / "home")
    rec = mgr.create("", "orphaned reminder", delay_seconds=0.05)
    await asyncio.sleep(0.15)

    updated = mgr.get(rec.id)
    assert updated.status == "active"
    assert updated.runCount == 0
    assert updated.lastDelivery is None
    assert updated.lastError == "no schedule delivery handler configured"
    await mgr.stop_all()


@pytest.mark.asyncio
async def test_schedule_delivers_to_existing_session_and_runs_agent(tmp_path: Path) -> None:
    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"
    state.settings.provider = "mock"
    state.settings.model = "mock-echo"

    session = state.create_session(cwd=str(tmp_path), provider="mock", model="mock-echo")
    assert len(session.events) == 0

    rec = state.schedules.create(
        session.id,
        "Run scheduled health check",
        delay_seconds=0.05,
    )
    await asyncio.sleep(0.2)
    await state.wait_idle(session.id, timeout=5.0)

    updated = state.schedules.get(rec.id)
    assert updated.status == "completed"
    assert updated.runCount == 1
    assert updated.lastError is None
    assert updated.lastDelivery is not None
    assert updated.lastDelivery.targetSessionId == session.id
    assert updated.lastDelivery.messageId != ""
    assert updated.lastDelivery.deliveredAt > 0

    # Verify session actually received the message and executed a real model turn
    event_types = [ev.type for ev in session.events]
    assert "turn/start" in event_types
    assert "user/message" in event_types
    assert "assistant/message" in event_types
    assert "turn/end" in event_types

    sched_msgs = [
        ev.data
        for ev in session.events
        if ev.type == "user/message" and getattr(ev.data.source, "kind", None) == "schedule"
    ]
    assert len(sched_msgs) == 1
    assert sched_msgs[0].id == updated.lastDelivery.messageId
    assert sched_msgs[0].source.scheduleId == rec.id
    await state.close_async()


@pytest.mark.asyncio
async def test_schedule_with_new_target_creates_session_and_runs_agent(tmp_path: Path) -> None:
    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"
    state.settings.provider = "mock"
    state.settings.model = "mock-echo"

    rec = state.schedules.create(
        "",
        "Daily digest task",
        title="Daily Digest",
        cwd=str(tmp_path),
        agent_preset="minimal",
        delay_seconds=0.05,
    )
    assert rec.targetKind == "new"
    await asyncio.sleep(0.25)

    updated = state.schedules.get(rec.id)
    assert updated.status == "completed"
    assert updated.runCount == 1
    assert updated.lastDelivery is not None
    target_sid = updated.lastDelivery.targetSessionId
    assert target_sid != ""

    await state.wait_idle(target_sid, timeout=5.0)
    created_session = state.session(target_sid)
    assert created_session.header.agentPreset == "minimal"
    assert created_session.header.title == "Daily Digest"
    assert any(ev.type == "assistant/message" for ev in created_session.events)
    await state.close_async()


@pytest.mark.asyncio
async def test_schedule_failed_delivery_records_error_without_marking_completed(tmp_path: Path) -> None:
    state = build_state(home=tmp_path / "home")
    rec = state.schedules.create(
        "nonexistent-session-id",
        "This should fail cleanly",
        delay_seconds=0.05,
    )
    await asyncio.sleep(0.15)

    updated = state.schedules.get(rec.id)
    assert updated.status == "active"
    assert updated.runCount == 0
    assert updated.lastDelivery is None
    assert updated.lastError is not None
    assert "nonexistent-session-id" in updated.lastError or "not found" in updated.lastError.lower()
    await state.close_async()
