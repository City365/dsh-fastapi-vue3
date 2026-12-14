"""End-to-end invariants for autonomous work, delegation and shared ownership."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from dsh.contracts import HarnessError, TextBlock, ToolRunContext, create_user_message
from dsh.goal import GoalStore
from dsh.server.app import create_app
from dsh.server.state import build_state


async def test_round_budget_history_restart_and_fork(tmp_path):
    state = build_state(tmp_path)
    session = state.create_session(provider="mock")
    sid = session.id
    try:
        state.goals.set(sid, "budget", max_rounds=2)
        state.arm_goal(sid)
        await state.wait_idle(sid, timeout=5)
        goal = state.goals.get(sid)
        assert (goal.rounds, goal.blocker, goal.status) == (2, "round-limit", "blocked")
        assert [e.data.source.round for e in session.events if e.type == "user/message"
                and e.data.source.kind == "goal"] == [1, 2]
        fork = state.fork_session(sid)
        assert state.goals.get(fork.id).rounds == 2
        state.goals.set(sid, "next", new=True)
        assert state.goals.get(fork.id).status == "blocked"
    finally:
        await state.close_async()
    restored = build_state(tmp_path)
    try:
        restored.recover_scheduled_inboxes()
        assert restored.goals.get(sid).objective == "next"
        assert sid not in restored.goals.armed and sid not in restored._tasks
    finally:
        await restored.close_async()


async def test_pause_during_round_does_not_replay(tmp_path, monkeypatch):
    host = build_state(tmp_path)
    sid = host.create_session(provider="mock").id
    entered = asyncio.Event()
    release = asyncio.Event()
    adapter = host.llm.adapter_for("mock")
    original = adapter.stream

    async def slow(options):
        entered.set()
        await release.wait()
        async for chunk in original(options):
            yield chunk

    monkeypatch.setattr(adapter, "stream", slow)
    try:
        host.goals.set(sid, "check", max_rounds=3)
        host.arm_goal(sid)
        await asyncio.wait_for(entered.wait(), 3)
        host.interrupt(sid)
        release.set()
        await host.wait_idle(sid, timeout=5)
        assert host.goals.get(sid).status == "paused"
        host.enqueue(sid, create_user_message([TextBlock(text="manual")]))
        await host.wait_idle(sid, timeout=5)
        assert host.goals.get(sid).rounds == 1
    finally:
        release.set()
        await host.close_async()


async def test_goal_revision_guard_and_completion(tmp_path):
    host = build_state(tmp_path)
    sid = host.create_session(provider="mock").id
    try:
        goal = host.goals.set(sid, "first")
        tool = host.registry.resolve("update_goal")
        ctx = ToolRunContext("a", tool.name, {}, session_id=sid)
        payload = {"goal_id": goal.id, "revision": goal.revision, "action": "complete"}
        await host.commands.execute_command(host, sid, "goal", "edit second")
        with pytest.raises(HarnessError):
            await tool.execute(payload, ctx)
        await tool.execute({**payload, "revision": 2}, ctx)
        assert GoalStore(tmp_path).get(sid).status == "achieved"
    finally:
        await host.close_async()


def test_team_claim_dependency_and_stale_update(tmp_path):
    state = build_state(tmp_path)
    root = state.create_session(provider="mock")
    url = "/api/sessions/" + root.id
    with TestClient(create_app(state)) as client:
        child = client.post(url + "/subagents", json={"prompt": "check"}).json()["subagent"]["sessionId"]
        client.put(url + "/team/mode", json={"enabled": True})
        board = url + "/team/tasks"
        task = client.post(board, json={"title": "A"}).json()["task"]
        dep = client.post(board, json={"title": "B", "dependencies": [task["id"]]}).json()["task"]
        change = {"revision": 1, "status": "in_progress", "owner": "self"}
        assert client.patch(board + "/" + dep["id"], json=change).status_code == 409
        assert client.patch(board + "/" + task["id"], json={"revision": 1, "dependencies": [dep["id"]]}).status_code == 400
        member = board.replace(root.id, child) + "/" + task["id"]
        claim = client.patch(member, json=change).json()["task"]
        assert claim["owner"] == child and claim["revision"] == 2
        assert client.patch(board + "/" + task["id"], json=change).status_code == 409
        assert client.patch(member, json={"revision": 2, "status": "completed"}).status_code == 200
        assert client.patch(board + "/" + dep["id"], json=change).status_code == 200
        assert client.post(board, json={"title": "C", "owner": "missing"}).status_code == 400
        assert state.agent_roster(child)[1]["sessionId"] == child


async def test_round_waits_for_child_and_combines_notice(tmp_path, monkeypatch):
    state = build_state(tmp_path)
    session = state.create_session(provider="mock")
    sid = session.id
    state.agent_for(sid)
    release = asyncio.Event()
    entered = asyncio.Event()
    adapter = state.llm.adapter_for("mock")
    original = adapter.stream

    async def gated(options):
        entered.set()
        await release.wait()
        async for chunk in original(options):
            yield chunk

    monkeypatch.setattr(adapter, "stream", gated)
    try:
        child = await state.subagents.invoke(sid, "review")
        await asyncio.wait_for(entered.wait(), 3)
        await state.commands.execute_command(state, sid, "goal", "--rounds 2 limited")
        await state.wait_idle(sid, timeout=3)
        assert not any(e.type == "turn/start" for e in session.events)
        release.set()
        await state.subagents.wait_agent(sid, child.id)
        await state.wait_idle(sid, timeout=5)
        assert sum(e.type == "turn/start" for e in session.events) == 2
        sources = [e.data.source.kind for e in session.events if e.type == "user/message"]
        assert sources.count("subagent-settled") == 1
        assert sources.count("goal") == 2
    finally:
        release.set()
        await state.close_async()


async def test_busy_tree_rejects_resume_before_enqueue(tmp_path, monkeypatch):
    state = build_state(tmp_path)
    sid = state.create_session(provider="mock").id
    state.subagents.max_parallel = 1
    hold = asyncio.Event()
    try:
        one = await state.subagents.invoke(sid, "first")
        await state.subagents.wait_agent(sid, one.id)
        original = state.subagents._runner

        async def gated(record, prompt):
            await hold.wait()
            return await original(record, prompt)

        monkeypatch.setattr(state.subagents, "_runner", gated)
        two = await state.subagents.invoke(sid, "second")
        with pytest.raises(HarnessError, match="上限"):
            state.enqueue(one.id, create_user_message([TextBlock(text="rejected")]))
        assert not state.agent_for(one.id).inbox.next_turn
        with pytest.raises(HarnessError, match="上限"):
            await state.subagents.send_message(sid, one.id, "rejected")
        await state.subagents.stop_agent(sid, two.id)
        assert state.subagents.running_for_root(sid) == 0
    finally:
        hold.set()
        await state.close_async()


async def test_goal_log_projection_fork_and_clear(tmp_path):
    host = build_state(tmp_path)
    session = host.create_session(provider="mock")
    sid = session.id
    try:
        host.goals.set(sid, "first")
        boundary = session.events[-1].seq
        host.goals.set(sid, "second")
        branch = host.fork_session(sid, up_to_seq=boundary)
        assert host.goals.get(branch.id).objective == "first"
        await host.commands.execute_command(host, sid, "goal", "clear")
        assert session.events[-1].data["operation"] == "clear"
        assert not host.goals.get(sid)
        host.goals._path(branch.id).unlink()
    finally:
        await host.close_async()
    restored = build_state(tmp_path)
    try:
        restored.session(branch.id)
        assert restored.goals.get(branch.id).objective == "first"
        assert not restored.goals.armed
    finally:
        await restored.close_async()


async def test_automatic_block_requires_three_distinct_rounds(tmp_path):
    host = build_state(tmp_path)
    session = host.create_session(provider="mock")
    sid = session.id
    try:
        goal = host.goals.set(sid, "goal")
        host.goals.attempts[sid] = (goal.id, goal.revision)
        tool = host.registry.resolve("update_goal")
        ctx = ToolRunContext("check", tool.name, {}, session_id=sid)
        args = {"goal_id": goal.id, "revision": 1, "action": "blocked", "blocked_reason": "missing file"}
        for index in (1, 1, 2, 3):
            goal.rounds = index
            host.goals.write(sid, goal)
            await tool.execute(args, ctx)
            assert host.goals.get(sid).status == ("blocked" if index == 3 else "active")
        with pytest.raises(HarnessError):
            await host.registry.resolve("create_goal").execute({"objective": "unsafe"}, ctx)
    finally:
        await host.close_async()


async def test_named_relay_sibling_lead_and_ancestor_scope(tmp_path):
    host = build_state(tmp_path)
    root = host.create_session(provider="mock")
    outside = host.create_session(provider="mock")
    manager = host.subagents
    try:
        left = await manager.invoke(root.id, "left", role="left")
        right = await manager.invoke(root.id, "right", role="right")
        for child in (left, right):
            await manager.wait_agent(root.id, child.id)
        nested = await manager.invoke(right.id, "nested", role="nested")
        await manager.wait_agent(right.id, nested.id)
        ctx = ToolRunContext("relay", "send_message", {}, session_id=left.id)
        roster = await host.registry.resolve("list_agents").execute({}, ctx)
        assert {a["name"] for a in roster["agents"]} == {"lead", "left", "right", "right/nested"}
        relay = host.registry.resolve("send_message")
        for target, sid in (("lead", root.id), ("right", right.id)):
            ack = await relay.execute({"agent": target, "message": "note"}, ctx)
            await host.wait_idle(sid, timeout=5)
            delivered = [e.data for e in host.session(sid).events
                         if e.type == "user/message" and e.data.id == ack["messageId"]]
            assert len(delivered) == 1 and delivered[0].source.senderSessionId == left.id
        for target in ("left", outside.id):
            with pytest.raises(HarnessError):
                await relay.execute({"agent": target, "message": "invalid"}, ctx)
        stop = host.registry.resolve("interrupt_agent")
        with pytest.raises(HarnessError):
            await stop.execute({"agent": "right/nested"}, ctx)
        ctx.session_id = root.id
        assert await stop.execute({"agent": "right/nested"}, ctx) == {"accepted": True}
    finally:
        await host.close_async()
