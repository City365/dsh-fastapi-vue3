"""End-to-end tests proving real session-backed AgentLoop execution for delegated subagents."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dsh.server.app import create_app
from dsh.server.state import SESSIONS_DIRNAME, build_state
from dsh.subagent import SUBAGENT_DELEGATION_CONTEXT


@pytest.mark.asyncio
async def test_real_subagent_persists_canonical_v4_child_session_and_runs_llm(tmp_path: Path) -> None:
    state = build_state(tmp_path)
    try:
        parent = state.create_session(cwd=str(tmp_path), provider="mock", model="mock-1", title="Parent Task")

        launched = await state.subagents.invoke(
            parent.id,
            "Audit backend subagent architecture",
            role="architect",
            preset="standard",
        )
        assert launched.sessionId is not None
        assert launched.id == launched.sessionId

        settled = await state.subagents.wait_agent(parent.id, launched.id, timeout_seconds=10.0)
        assert settled.status == "completed"
        assert settled.turnCount == 1
        assert settled.stepCount >= 1
        assert settled.totalTokens > 0
        assert settled.provider == "mock"
        assert settled.model == "mock-echo"
        # Must be a real LLM reply, never the old echo stub
        assert settled.result is not None
        assert not settled.result.startswith("[architect] completed:")

        # Verify canonical TS-compliant Line-1 v4 SessionHeader on disk
        log_path = tmp_path / SESSIONS_DIRNAME / settled.sessionId / "session.v4.jsonl"
        assert log_path.is_file()
        lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        header = lines[0]
        assert header["type"] == "session"
        assert header["version"] == 4
        assert header["id"] == settled.sessionId
        assert header["parentSession"] == parent.id
        assert header["origin"] == "subagent"
        assert header["isSeeded"] is False
        assert header["delegationDepth"] == 1
        assert header["agentPreset"] == "standard"
        assert header["cwd"] == str(tmp_path)

        event_types = [row["type"] for row in lines[1:]]
        assert "system/message" in event_types
        assert "turn/start" in event_types
        assert "user/message" in event_types
        assert "assistant/message" in event_types
        assert "turn/end" in event_types

        # System prompt must include official delegation scope context + role
        sys_events = [row for row in lines[1:] if row["type"] == "system/message"]
        sys_text = sys_events[0]["data"]["message"]["content"][0]["text"]
        assert SUBAGENT_DELEGATION_CONTEXT in sys_text
        assert "Delegated subagent role: architect" in sys_text

        # User message carries canonical DSH agent-message relay attribution
        user_events = [row for row in lines[1:] if row["type"] == "user/message"]
        assert user_events[0]["data"]["source"]["kind"] == "agent-message"
        assert user_events[0]["data"]["source"]["form"] == "relay"
        assert user_events[0]["data"]["source"]["senderSessionId"] == parent.id
    finally:
        await state.close_async()


@pytest.mark.asyncio
async def test_real_subagent_continuable_send_agent_message(tmp_path: Path) -> None:
    state = build_state(tmp_path)
    try:
        parent = state.create_session(cwd=str(tmp_path), provider="mock", model="mock-1", title="Coordinator")
        child = await state.subagents.invoke(parent.id, "Step 1: inspect files", role="researcher")
        first = await state.subagents.wait_agent(parent.id, child.id, timeout_seconds=10.0)
        assert first.status == "completed"
        assert first.turnCount == 1

        # Send a follow-up message after Turn 1 settled -> triggers a real Turn 2 on the same child session
        entry = await state.subagents.send_message(
            parent.id,
            child.id,
            "Step 2: summarize findings briefly",
            sender="coordinator",
        )
        assert entry["sender"] == "coordinator"
        second = await state.subagents.wait_agent(parent.id, child.id, timeout_seconds=10.0)
        assert second.status == "completed"
        assert second.turnCount == 2

        child_session = state.session(child.sessionId or child.id)
        user_msgs = [
            ev.data.content[0].text
            for ev in child_session.events
            if getattr(ev, "type", None) == "user/message"
        ]
        assert len(user_msgs) == 2
        assert user_msgs[1].startswith("Agent coordinator sent a message:\nStep 2:")
    finally:
        await state.close_async()


@pytest.mark.asyncio
async def test_subagent_depth_cap_sidebar_filtering_fleet_and_restart_hydration(tmp_path: Path) -> None:
    state = build_state(tmp_path)
    try:
        parent = state.create_session(cwd=str(tmp_path), provider="mock", model="mock-1", title="Root Session")
        # Chain depth 1 -> 2 -> 3 succeeds; depth 4 must fail with DELEGATION_DEPTH_EXCEEDED
        d1 = await state.subagents.invoke(parent.id, "Level 1 task", role="L1")
        await state.subagents.wait_agent(parent.id, d1.id, timeout_seconds=10.0)
        assert d1.delegationDepth == 1

        d2 = await state.subagents.invoke(d1.id, "Level 2 task", role="L2")
        await state.subagents.wait_agent(d1.id, d2.id, timeout_seconds=10.0)
        assert d2.delegationDepth == 2

        d3 = await state.subagents.invoke(d2.id, "Level 3 task", role="L3")
        await state.subagents.wait_agent(d2.id, d3.id, timeout_seconds=10.0)
        assert d3.delegationDepth == 3

        with pytest.raises(Exception) as exc_info:
            await state.subagents.invoke(d3.id, "Level 4 forbidden", role="L4")
        assert getattr(exc_info.value, "code", "") == "DELEGATION_DEPTH_EXCEEDED"

        # Add a team task so Fleet verifies both subagents + tasks
        state.team.create_task(parent.id, "Review multi-agent runtime", owner="L1")

        app = create_app(state)
        with TestClient(app) as client:
            # Sidebar default listing omits `origin == "subagent"` sessions
            sidebar_res = client.get("/api/sessions")
            assert sidebar_res.status_code == 200
            sidebar_ids = {s["id"] for s in sidebar_res.json()["sessions"]}
            assert parent.id in sidebar_ids
            assert d1.id not in sidebar_ids

            # Explicit `include_subagents=true` returns all
            all_res = client.get("/api/sessions", params={"include_subagents": "true"})
            assert all_res.status_code == 200
            all_ids = {s["id"] for s in all_res.json()["sessions"]}
            assert {parent.id, d1.id, d2.id, d3.id}.issubset(all_ids)

            # Parent's subagents endpoint returns the real child record
            sub_res = client.get(f"/api/sessions/{parent.id}/subagents")
            assert sub_res.status_code == 200
            subs = sub_res.json()["subagents"]
            assert len(subs) == 1
            assert subs[0]["sessionId"] == d1.id
            assert subs[0]["role"] == "L1"

            # dsh-context Fleet aggregates child telemetry + team tasks
            ctx_res = client.get(f"/api/plugins/dsh-context/sessions/{parent.id}")
            assert ctx_res.status_code == 200
            fleet = ctx_res.json()["fleet"]
            assert len(fleet["subagents"]) == 1
            assert fleet["subagents"][0]["sessionId"] == d1.id
            assert fleet["subagents"][0]["totalTokens"] > 0
            assert fleet["totals"]["subagentTokens"] > 0
            assert len(fleet["tasks"]) == 1
            assert fleet["tasks"][0]["title"] == "Review multi-agent runtime"
    finally:
        await state.close_async()

    # Simulate a full server restart: a fresh AppState hydrates persisted child sessions from disk
    state_restarted = build_state(tmp_path)
    try:
        hydrated = state_restarted.list_subagents(parent.id)
        assert len(hydrated) == 1
        assert hydrated[0]["sessionId"] == d1.id
        assert hydrated[0]["role"] == "L1"
        assert hydrated[0]["status"] == "completed"
        assert hydrated[0]["turnCount"] == 1
        assert hydrated[0]["totalTokens"] > 0

        # Depth enforcement must ALSO survive restart (reading persisted header.delegationDepth == 3)
        with pytest.raises(Exception) as exc_after_restart:
            await state_restarted.subagents.invoke(d3.id, "Still depth 4 after restart", role="L4")
        assert getattr(exc_after_restart.value, "code", "") == "DELEGATION_DEPTH_EXCEEDED"
    finally:
        await state_restarted.close_async()
