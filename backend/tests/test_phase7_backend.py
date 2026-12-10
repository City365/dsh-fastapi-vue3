"""Regression tests for Phase 7 capabilities: jobs, subagents, team, goal, schedule, skills, presets, MCP, FTS5 search, and v0→v4 migration."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dsh.contracts import TextBlock, create_user_message
from dsh.goal import GoalStore
from dsh.jobs import JobManager
from dsh.mcp import McpManager
from dsh.preset import PresetRegistry
from dsh.schedule import ScheduleManager, cron_matches
from dsh.server.app import create_app
from dsh.server.state import build_state
from dsh.session_query import SessionSearchIndex, migrate_session_record
from dsh.skill import SkillLoader
from dsh.subagent import SubagentManager
from dsh.team import TeamBoard


@pytest.mark.asyncio
async def test_job_manager_start_output_and_stop(tmp_path: Path) -> None:
    jobs = JobManager()
    try:
        rec = await jobs.start("s1", f'"{sys.executable}" -c "print(\'job-hello\')"', cwd=str(tmp_path))
        done = await jobs.wait("s1", rec.id, timeout=10.0)
        assert done.status == "completed"
        assert done.exitCode == 0
        out = jobs.output("s1", rec.id)
        joined = out.get("output") or "\n".join(out.get("lines") or [])
        assert "job-hello" in joined
    finally:
        await jobs.close_all()


@pytest.mark.asyncio
async def test_subagent_manager_depth_cap_and_wait() -> None:
    async def runner(rec, prompt: str) -> str:
        return f"done:{rec.role}:{prompt}"

    mgr = SubagentManager(max_depth=2, runner=runner)
    try:
        child = await mgr.invoke("parent-1", "inspect code", role="researcher", parent_depth=0)
        settled = await mgr.wait_agent("parent-1", child.id, timeout_seconds=5.0)
        assert settled.status == "completed"
        assert "done:researcher:inspect code" in (settled.result or "")

        with pytest.raises(Exception) as exc:
            await mgr.invoke("parent-1", "too deep", parent_depth=2)
        assert getattr(exc.value, "code", "") == "DELEGATION_DEPTH_EXCEEDED"
    finally:
        await mgr.close_all()


def test_team_goal_schedule_skills_presets_and_mcp(tmp_path: Path) -> None:
    # TeamBoard persistence
    board = TeamBoard(tmp_path)
    task = board.create_task("s1", "Implement parser", description="Parse AST")
    updated = board.update_task("s1", task.id, status="completed", result="ok")
    assert updated.status == "completed"
    assert len(TeamBoard(tmp_path).list_tasks("s1")) == 1

    # GoalStore persistence
    goals = GoalStore(tmp_path)
    goal = goals.set("s1", "Achieve 100% parity", criteria=[{"id": "c1", "text": "Pass tests", "done": True}])
    assert goal.objective == "Achieve 100% parity"
    assert GoalStore(tmp_path).get("s1") is not None

    # ScheduleManager + cron matcher
    from datetime import datetime, timezone

    dt = datetime(2026, 6, 15, 10, 30, tzinfo=timezone.utc)
    assert cron_matches("*/15 10 * * *", dt) is True
    assert cron_matches("0 12 * * *", dt) is False
    sched = ScheduleManager(tmp_path)
    rec = sched.create("s1", "Check CI", cron_expression="*/5 * * * *")
    assert len(sched.list("s1")) == 1
    assert sched.delete(rec.id) is True

    # SkillLoader SKILL.md discovery
    skill_dir = tmp_path / ".agents" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo skill description\n---\n# Demo\nFollow steps.\n",
        encoding="utf-8",
    )
    loader = SkillLoader(tmp_path)
    listed = loader.list_skills(cwd=tmp_path)
    assert any(s.name == "demo-skill" for s in listed)
    doc = loader.load_skill("demo-skill", cwd=tmp_path)
    assert "Follow steps." in doc.body

    # PresetRegistry
    presets = PresetRegistry()
    ids = {p.id for p in presets.list()}
    assert {"standard", "ptc", "minimal", "cordis"}.issubset(ids)

    # McpManager CRUD
    mcp = McpManager(tmp_path)
    cfg = mcp.upsert_server({"id": "local-echo", "name": "Local Echo", "transport": "stdio", "command": sys.executable})
    assert cfg.id == "local-echo"
    assert len(McpManager(tmp_path).list_servers()) == 1
    assert mcp.delete_server("local-echo") is True


def test_fts5_search_and_v0_to_v4_migration(tmp_path: Path) -> None:
    index = SessionSearchIndex(tmp_path)
    index.index_session("sess-a", title="Database Migration", cwd="/repo/db", content="SQLite FTS5 indexing works")
    index.index_session("sess-b", title="Frontend Theme", cwd="/repo/web", content="Dark mode tokens and CSS")

    hits = index.search("SQLite")
    assert len(hits) == 1
    assert hits[0].sessionId == "sess-a"

    raw_header = {"version": 1, "id": "legacy-1", "createdAt": 1700000000000, "cwd": "/legacy"}
    raw_events = [
        {"type": "message/user", "data": {"id": "u1", "role": "user", "content": [{"type": "text", "text": "hi"}]}},
        {"type": "tool/execution", "data": {"turn": 1, "step": 1}},
    ]
    v4_header, v4_events = migrate_session_record(raw_header, raw_events)
    assert v4_header["version"] == 4
    assert v4_header["type"] == "session"
    assert v4_events[0]["type"] == "user/message"
    assert v4_events[1]["type"] == "tool/result"
    # Source dicts must remain unmutated
    assert raw_header["version"] == 1
    assert raw_events[0]["type"] == "message/user"


def test_phase7_http_routes_and_catalog_presets(tmp_path: Path) -> None:
    state = build_state(tmp_path)
    app = create_app(state)
    with TestClient(app) as client:
        catalog = client.get("/api/catalog").json()
        assert len(catalog["agents"]) >= 4
        tool_names = {t["name"] for t in catalog["tools"]}
        assert {"ask_user_question", "enter_plan_mode", "exit_plan_mode", "apply_patch", "read_image", "load_skill"}.issubset(
            tool_names
        )

        # Create session and verify FTS5 search route doesn't collide with /api/sessions/{id}
        created = client.post("/api/sessions", json={"title": "Searchable Alpha"}).json()["session"]
        sid = created["header"]["id"]
        sess = state.session(sid)
        sess.append("user/message", create_user_message([TextBlock(text="quantum entanglement query")]), surface_op="append")

        search_res = client.get("/api/sessions/search", params={"q": "quantum", "reindex": "true"})
        assert search_res.status_code == 200
        assert any(hit["sessionId"] == sid for hit in search_res.json()["hits"])

        # Presets, skills, team, goal, schedules, MCP routes
        assert client.get("/api/presets").status_code == 200
        assert client.get("/api/skills").status_code == 200
        assert client.post(f"/api/sessions/{sid}/team/tasks", json={"title": "Task A"}).status_code == 200
        assert len(client.get(f"/api/sessions/{sid}/team/tasks").json()["tasks"]) == 1
        assert client.put(f"/api/sessions/{sid}/goal", json={"objective": "Ship 1:1 replica"}).status_code == 200
        assert client.get(f"/api/sessions/{sid}/goal").json()["goal"]["objective"] == "Ship 1:1 replica"
        assert (
            client.post(
                "/api/mcp/servers",
                json={"id": "demo-http", "name": "Demo HTTP", "transport": "http", "url": "http://127.0.0.1:1/mcp"},
            ).status_code
            == 200
        )
        assert len(client.get("/api/mcp/servers").json()["servers"]) == 1
        assert client.delete("/api/mcp/servers/demo-http").status_code == 200
