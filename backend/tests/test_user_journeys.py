"""Cross-layer checks for user actions on long histories and delegated chats."""

import asyncio

from fastapi.testclient import TestClient

from dsh.contracts import TextBlock, TurnStartData, create_user_message
from dsh.core.session import SessionSummary
from dsh.server.app import create_app
from dsh.server.state import build_state


def test_missing_attachment_rejects_entire_prompt(tmp_path):
    state = build_state(tmp_path)
    session = state.create_session()
    with TestClient(create_app(state)) as client:
        response = client.post(
            f"/api/sessions/{session.id}/messages",
            json={"text": "read this", "attachments": ["att_" + "0" * 24]},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "INVALID_MESSAGE"
        assert not session.events


def test_parent_and_older_child_remain_visible_after_500_delegations(tmp_path, monkeypatch):
    state = build_state(tmp_path)
    parent = state.create_session()
    child = state.store.create(header_meta={"origin": "subagent", "parentSession": parent.id})
    rows = [SessionSummary(id=str(i), origin="subagent", createdAt=i, updatedAt=i) for i in range(501)]
    rows.extend(state.store.list())
    monkeypatch.setattr(state.store, "list", lambda limit, offset=0: rows[offset:offset + limit])
    assert [item["id"] for item in state.list_sessions()] == [parent.id]
    assert [item["id"] for item in state.list_subagents(parent.id)] == [child.id]
    state.close()


def test_crashed_child_is_stopped_for_both_dashboard_and_wait(tmp_path):
    state = build_state(tmp_path)
    parent = state.create_session()
    child = state.store.create(header_meta={"origin": "subagent", "parentSession": parent.id})
    child.append("turn/start", TurnStartData(turn=1))
    state.close()
    restored = build_state(tmp_path)
    assert restored.list_subagents(parent.id)[0]["status"] == "stopped"
    assert restored.subagents.get(parent.id, child.id).status == "stopped"
    restored.close()


async def test_user_continuation_updates_child_and_parent_after_restart(tmp_path):
    state = build_state(tmp_path)
    parent = state.create_session(provider="mock")
    child = await state.subagents.invoke(parent.id, "start")
    await state.subagents.wait_agent(parent.id, child.id, timeout_seconds=5)
    await state.close_async()
    state = build_state(tmp_path)
    try:
        state.enqueue(child.id, create_user_message([TextBlock(text="second")]))
        assert state.list_subagents(parent.id)[0]["status"] == "running"
        await state.wait_idle(child.id, timeout=5)
        record = state.subagents.get(parent.id, child.id)
        assert record.turnCount == 2
        state.enqueue(child.id, create_user_message([TextBlock(text="third")]))
        await state.wait_idle(child.id, timeout=5)
        assert record.turnCount == 3
        assert record.status == "completed"
        assert state.list_subagents(parent.id)[0]["turnCount"] == 3
    finally:
        await state.close_async()


def test_goal_command_rest_and_legacy_recovery(tmp_path):
    state = build_state(tmp_path)
    session = state.create_session()
    legacy = tmp_path / "sessions" / session.id / "goal.txt"
    legacy.write_text("legacy task", encoding="utf-8")
    url = f"/api/sessions/{session.id}"
    with TestClient(create_app(state)) as client:
        assert client.get(url + "/goal").json()["goal"]["objective"] == "legacy task"
        client.post(url + "/commands/goal", json={"args": "review"})
        first = client.get(url + "/goal").json()["goal"]
        assert first["objective"] == "review"
        paused = client.patch(url + "/goal", json={"action": "pause", "updatedAt": first["updatedAt"]})
        assert paused.json()["goal"]["status"] == "paused"
        assert client.patch(url + "/goal", json={"action": "clear", "updatedAt": first["updatedAt"]}).status_code == 409
        updated = client.put(url + "/goal", json={"objective": "ship"}).json()["goal"]
        assert client.post(url + "/commands/goal").json()["data"]["goal"] == "ship"
        client.patch(url + "/goal", json={"action": "clear", "updatedAt": updated["updatedAt"]})
        assert client.get(url + "/goal").json()["goal"] is None


async def test_standard_goal_reaches_request_and_pause_replaces_it(tmp_path):
    state = build_state(tmp_path)
    session = state.create_session(provider="mock", agent_preset="standard")
    try:
        await state.commands.execute_command(state, session.id, "goal", "check-142")
        for status in ("active", "paused"):
            if status == "paused":
                state.goals.set(session.id, "check-142", status=status)
            state.enqueue(session.id, create_user_message([TextBlock(text="continue")]))
            await state.wait_idle(session.id, timeout=5)
            sections = [
                section.text for event in session.events if event.type == "user/message"
                for section in getattr(event.data.source, "sections", []) if section.name == "goal:current"
            ]
            assert ("check-142" in sections[-1]) == (status == "active")
    finally:
        await state.close_async()


async def test_human_message_during_delegation_uses_one_driver(tmp_path, monkeypatch):
    state = build_state(tmp_path)
    parent = state.create_session(provider="mock")
    adapter = state.llm.adapter_for("mock")
    original = adapter.stream
    started = asyncio.Event()
    release = asyncio.Event()

    async def gated(options):
        started.set()
        await release.wait()
        async for chunk in original(options):
            yield chunk

    monkeypatch.setattr(adapter, "stream", gated)
    try:
        child = await state.subagents.invoke(parent.id, "first")
        await asyncio.wait_for(started.wait(), timeout=5)
        state.enqueue(child.id, create_user_message([TextBlock(text="follow up once")]))
        release.set()
        settled = await state.subagents.wait_agent(parent.id, child.id, timeout_seconds=5)
        assert settled.status == "completed"
        assert settled.turnCount == 2
        messages = [e.data for e in state.session(child.id).events if e.type == "user/message"]
        assert sum("follow up once" in str(msg.content) for msg in messages) == 1
    finally:
        await state.close_async()
