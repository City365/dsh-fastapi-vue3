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


@pytest.mark.asyncio
async def test_run_now_preserves_timer_and_reuses_target_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from httpx import ASGITransport, AsyncClient

    from dsh.schedule import scheduler
    from dsh.server.app import create_app

    home = tmp_path / "home"
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    offset = 0
    wall_time = scheduler._now_ms
    monkeypatch.setattr(scheduler, "_now_ms", lambda: wall_time() + offset)

    state = build_state(home=home)
    async with AsyncClient(transport=ASGITransport(app=create_app(state)), base_url="http://test") as client:
        response = await client.post("/api/schedules", json={
            "title": "Reusable digest",
            "prompt": "First delivery snapshot",
            "targetKind": "new_once",
            "delaySeconds": 3600,
        })
        assert response.status_code == 200
        record = response.json()["schedule"]
        schedule_id = record["id"]
        assert record["sessionId"] == ""
        next_run = record["nextRunAt"]
        response = await client.post(f"/api/schedules/{schedule_id}/run")
        assert response.status_code == 200
        first = response.json()["schedule"]
        target = first["sessionId"]
        assert target
        assert first["status"] == "active"
        assert first["nextRunAt"] == next_run
        assert first["lastDelivery"]["targetSessionId"] == target
        assert first["lastDelivery"]["prompt"] == "First delivery snapshot"
        assert first["lastDelivery"]["scheduledAt"] < next_run
        duplicate = await client.post(f"/api/schedules/{schedule_id}/run")
        assert duplicate.status_code == 409
        assert duplicate.json()["error"]["code"] == "SCHEDULE_COOLDOWN"
        await state.wait_idle(target, timeout=5)
    await state.close_async()

    offset = scheduler.RUN_NOW_INTERVAL_MS + 10
    state = build_state(home=home)
    async with AsyncClient(transport=ASGITransport(app=create_app(state)), base_url="http://test") as client:
        response = await client.patch(
            f"/api/schedules/{schedule_id}", json={"prompt": "Second delivery snapshot", "status": "paused"}
        )
        assert response.status_code == 200
        response = await client.post(f"/api/schedules/{schedule_id}/run")
        assert response.status_code == 200
        second = response.json()["schedule"]
        assert second["status"] == "paused"
        assert second["nextRunAt"] == next_run
        assert second["sessionId"] == target
        assert second["lastDelivery"]["messageId"] != first["lastDelivery"]["messageId"]
        recent = (await client.get(f"/api/schedules/{schedule_id}/deliveries?limit=1")).json()
        older = (
            await client.get(f"/api/schedules/{schedule_id}/deliveries?limit=1&before={recent['nextBefore']}")
        ).json()
        assert [entry["prompt"] for page in (recent, older) for entry in page["deliveries"]] == [
            "Second delivery snapshot", "First delivery snapshot"
        ]
        assert older["nextBefore"] is None
        await state.wait_idle(target, timeout=5)
        messages = [
            ev.data.content[0].text for ev in state.session(target).events
            if ev.type == "user/message" and ev.data.source.kind == "schedule"
        ]
        assert messages == ["First delivery snapshot", "Second delivery snapshot"]
    await state.close_async()


@pytest.mark.asyncio
async def test_immediate_dispatch_serializes_and_does_not_complete_task(tmp_path: Path) -> None:
    from dsh.contracts import HarnessError

    entered = asyncio.Event()
    release = asyncio.Event()

    async def deliver(record):
        entered.set()
        await release.wait()
        return {"messageId": "delivery", "targetSessionId": record.sessionId}

    manager = ScheduleManager(tmp_path, on_trigger=deliver)
    record = manager.create("session", "instruction", delay_seconds=3600)
    manager.update(record.id, status="completed")
    pending = asyncio.create_task(manager.run_now(record.id))
    await entered.wait()
    try:
        with pytest.raises(HarnessError) as concurrent:
            await manager.run_now(record.id)
        assert concurrent.value.code == "SCHEDULE_BUSY"
        with pytest.raises(HarnessError):
            manager.delete(record.id)
    finally:
        release.set()
    saved = await pending
    assert saved.status == "completed"
    assert saved.nextRunAt is None
    assert saved.runCount == 1
    assert saved.lastDelivery.prompt == "instruction"
    await manager.stop_all()


@pytest.mark.asyncio
async def test_history_cursor_stays_stable_across_appends_and_detects_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dsh.contracts import HarnessError
    from dsh.schedule import scheduler

    monkeypatch.setattr(scheduler, "MAX_DELIVERY_HISTORY", 4)
    monkeypatch.setattr(scheduler, "RUN_NOW_INTERVAL_MS", 0)

    async def deliver(record):
        # Equal and decreasing wall-clock times must not change append order.
        return {"messageId": str(record.runCount + 1), "deliveredAt": 100 - record.runCount}

    manager = ScheduleManager(tmp_path, on_trigger=deliver)
    record = manager.create("session", "historical instruction", delay_seconds=3600)
    for _ in range(4):
        await manager.run_now(record.id)
    page = manager.delivery_history(record.id, before=None, limit=1)
    assert [item["messageId"] for item in page["deliveries"]] == ["4"]
    await manager.run_now(record.id)
    older = manager.delivery_history(record.id, before=page["nextBefore"], limit=2)
    assert [item["messageId"] for item in older["deliveries"]] == ["3", "2"]
    assert older["historyTruncated"]
    assert older["nextBefore"] is None
    with pytest.raises(HarnessError) as invalid:
        manager.delivery_history(record.id, before=2, limit=2)
    assert invalid.value.code == "INVALID_SCHEDULE_CURSOR"
    await manager.stop_all()


def test_legacy_schedule_target_and_receipt_are_read_without_inventing_prompt() -> None:
    from dsh.schedule import ScheduleRecord

    legacy = ScheduleRecord.from_dict({
        "id": "legacy", "targetKind": "new", "prompt": "Current instruction", "runCount": 7,
        "lastDelivery": {"messageId": "old", "targetSessionId": "previous", "deliveredAt": 10},
    })
    assert legacy.targetKind == "new"
    assert legacy.sessionId == ""
    assert len(legacy.deliveries) == 1
    assert legacy.deliveries[0].prompt is None
