"""End-to-end tests for per-session Agent Team Collaboration Mode gating & inheritance."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dsh.server.app import create_app
from dsh.server.state import build_state
from dsh.team import TEAM_TOOL_NAMES


def _schema_names(schemas: list) -> set[str]:
    names: set[str] = set()
    for entry in schemas:
        name = entry.get("name") if isinstance(entry, dict) else getattr(entry, "name", None)
        if name is None and isinstance(entry, dict) and isinstance(entry.get("function"), dict):
            name = entry["function"].get("name")
        if isinstance(name, str):
            names.add(name)
    return names


@pytest.mark.asyncio
async def test_team_mode_default_off_gates_tools_prompt_and_inherits_to_subagents(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(
        json.dumps({"provider": "mock", "model": "mock-echo", "cwd": str(workspace)}),
        encoding="utf-8",
    )
    state = build_state(home)
    root = state.create_session(cwd=str(workspace))
    child = state.store.create(
        cwd=str(workspace),
        model="mock-echo",
        title="Worker",
        header_meta={"parentSession": root.id, "origin": "subagent", "delegationDepth": 1},
    )
    state._sessions[child.id] = child

    root_agent = state.agent_for(root.id)
    child_agent = state.agent_for(child.id)

    # 1. Default OFF: team_task_* hidden from schemas, omitted from prompt, and rejected if invoked.
    assert state.is_team_mode_enabled(root.id) is False
    assert state.is_team_mode_enabled(child.id) is False
    assert TEAM_TOOL_NAMES.isdisjoint(_schema_names(root_agent._effective_schemas()))
    assert TEAM_TOOL_NAMES.isdisjoint(_schema_names(child_agent._effective_schemas()))
    assert "Agent Team Collaboration Mode" not in root_agent._assemble_prompt(root_agent._effective_schemas())

    denied = await state.pipeline.execute(
        call_id="c-team-off",
        name="team_task_create",
        arguments=json.dumps({"title": "Should fail when off"}),
        session_id=root.id,
        cwd=str(workspace),
    )
    assert denied.isError is True
    assert denied.error is not None and denied.error.info is not None
    assert denied.error.info.code == "PERMISSION_DENIED"

    # 2. Enable via REST API on root session -> persists, exposes tools & prompt to root AND child.
    app = create_app(state)
    with TestClient(app) as client:
        r_get = client.get(f"/api/sessions/{root.id}/team/mode")
        assert r_get.status_code == 200
        assert r_get.json()["enabled"] is False

        r_put = client.put(f"/api/sessions/{root.id}/team/mode", json={"enabled": True})
        assert r_put.status_code == 200
        assert r_put.json()["enabled"] is True

        r_child = client.get(f"/api/sessions/{child.id}/team/mode")
        assert r_child.status_code == 200
        assert r_child.json()["enabled"] is True
        assert r_child.json()["inherited"] is True
        assert r_child.json()["rootSessionId"] == root.id

    assert TEAM_TOOL_NAMES <= _schema_names(root_agent._effective_schemas())
    assert TEAM_TOOL_NAMES <= _schema_names(child_agent._effective_schemas())
    assert "Agent Team Collaboration Mode" in root_agent._assemble_prompt(root_agent._effective_schemas())
    assert "Agent Team Collaboration Mode" in child_agent._assemble_prompt(child_agent._effective_schemas())

    # 3. Child creates a team task -> visible on root's shared team board!
    created = await state.pipeline.execute(
        call_id="c-team-on",
        name="team_task_create",
        arguments=json.dumps({"title": "Shared task from child", "owner": "worker-1"}),
        session_id=child.id,
        cwd=str(workspace),
    )
    assert created.isError is False
    root_tasks = state.team.list_tasks(root.id)
    assert len(root_tasks) == 1
    assert root_tasks[0].title == "Shared task from child"

    # 4. Disable again -> tools hidden and calls denied again.
    state.set_team_mode(root.id, False)
    assert TEAM_TOOL_NAMES.isdisjoint(_schema_names(root_agent._effective_schemas()))
    denied2 = await state.pipeline.execute(
        call_id="c-team-off-2",
        name="team_task_list",
        arguments="{}",
        session_id=root.id,
        cwd=str(workspace),
    )
    assert denied2.isError is True
