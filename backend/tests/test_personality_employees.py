"""Exercise employee blueprints, group dispatch, and tool permissions in an isolated home."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dsh.contracts import ToolRunContext
from dsh.plugins.personality_employees import EmployeeBindings, EmployeeCatalog
from dsh.server.app import create_app
from dsh.server.state import build_state

PLUGIN = Path(__file__).resolve().parents[2] / "plugins" / "dsh-groupchat"
API = "/api/plugins/dsh-groupchat"


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("DSH_PERSONALITY_EMPLOYEES_DIR", str(tmp_path / "blueprints"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    state = build_state(tmp_path / "home")
    state.settings.provider = "mock"
    state.settings.model = "mock-echo"
    with TestClient(create_app(state)) as client:
        client.post("/api/plugins/install", json={"path": str(PLUGIN)}).raise_for_status()
        yield state, client


def workspace(client, path):
    path.mkdir(parents=True)
    return client.post("/api/workspaces", json={"rootPath": str(path)}).raise_for_status().json()["workspace"]["id"]


def add_employee(client, **changes):
    fields = {
        "id": "analyst", "name": "分析员", "summary": "核对指标",
        "prompt": "核对指标口径", "model": {"provider": "mock", "model": "mock-echo"},
    }
    return client.post(f"{API}/employees", json={**fields, **changes})


def supervisor(client, group):
    posted = client.post(f"{API}/action", json={"group": group, "action": "post", "text": "请核对这份工作资料"})
    assert posted.raise_for_status().json()["ok"]
    room = next(g for g in client.get(f"{API}/state").json()["groups"] if g["key"] == group)
    return next(m["id"] for m in room["members"] if m.get("role") == "supervisor")


def tool(state, client, sid, name, args):
    registered = state.registry.resolve(name)
    ctx = ToolRunContext(call_id="test", name=name, arguments=args, session_id=sid, cwd=state.session(sid).header.cwd)
    assert registered is not None
    return client.portal.call(registered.execute, args, ctx)


def dispatch(state, client, sid, **params):
    return tool(state, client, sid, "groupchat_dispatch", {"employee": "analyst", "purpose": "research", "task": "检查资料", **params})


def test_crud_join_and_dynamic_roster(app, tmp_path):
    state, client = app
    project = tmp_path / "project"
    group = workspace(client, project)
    admin = supervisor(client, group)
    assert add_employee(client, id="../bad").status_code == 400
    assert add_employee(client).status_code == 201
    assert add_employee(client).status_code == 409
    skill = tmp_path / "blueprints" / "analyst" / "skills" / "metric-check"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: metric-check\ndescription: Check metrics\n---\nCheck the denominator.", encoding="utf-8")
    before = tool(state, client, admin, "groupchat_members", {})["availableEmployees"]
    assert [(row["id"], row["inGroup"]) for row in before] == [("analyst", False)]
    assert not (project / ".dsh-group").exists()
    join = client.post(f"{API}/employees/analyst/join", json={"group": group}).raise_for_status().json()["binding"]
    target = project / ".dsh-group" / "analyst"
    assert (target.parent / ".gitignore").read_text().strip() == "*"
    assert "核对指标口径" in (target / "AGENTS.md").read_text(encoding="utf-8")
    assert (target / ".agents" / "skills" / "metric-check" / "SKILL.md").is_file()
    assert join["sessionIds"] == []
    assert tool(state, client, admin, "groupchat_members", {})["availableEmployees"][0]["inGroup"]
    assert client.patch(f"{API}/employees/analyst", json={"enabled": False}).status_code == 200
    assert client.get(f"{API}/employees?enabledOnly=true").json()["employees"] == []
    assert tool(state, client, admin, "groupchat_members", {})["availableEmployees"] == []
    assert dispatch(state, client, admin)["code"] == "EMPLOYEE_DISABLED"
    assert client.patch(f"{API}/employees/analyst", json={"enabled": True, "prompt": "新的指标职责"}).status_code == 200
    assert client.get(f"{API}/employees/analyst").json()["employee"]["prompt"].strip() == "新的指标职责"
    response = dispatch(state, client, admin)
    assert response["ok"]
    assert "新的指标职责" in (target / "AGENTS.md").read_text(encoding="utf-8")
    sid = response["sessionId"]
    assert not call_pipeline(state, client, sid, "skill", name="metric-check").isError
    home_skill = state.home / "skills" / "outside-skill"
    home_skill.mkdir(parents=True)
    (home_skill / "SKILL.md").write_text("Home-only instructions", encoding="utf-8")
    assert call_pipeline(state, client, sid, "skill", name="outside-skill").isError
    assert client.delete(f"{API}/employees/analyst").status_code == 200
    assert client.get(f"{API}/employees/analyst").status_code == 404
    assert client.get(f"/api/sessions/{response['sessionId']}").status_code == 200
    add_employee(client).raise_for_status()
    replacement = dispatch(state, client, admin)
    assert replacement["ok"] and replacement["sessionId"] != response["sessionId"]
    assert call_pipeline(state, client, response["sessionId"], "read", path="AGENTS.md").isError


def test_dispatch_modes_override_and_cross_group_bindings(app, tmp_path):
    state, client = app
    projects = [tmp_path / parent / "same" for parent in ("one", "two")]
    groups = [workspace(client, proj) for proj in projects]
    admins = [supervisor(client, group) for group in groups]
    add_employee(client).raise_for_status()
    first = dispatch(state, client, admins[0])
    second = dispatch(state, client, admins[0], employee="分析员")
    assert first["ok"] and not first["reused"]
    assert second["reused"] and second["sessionId"] == first["sessionId"]
    tasks = [dispatch(state, client, admins[0], dispatchMode="per_task") for _ in range(2)]
    assert all(item["ok"] and item["dispatchMode"] == "per_task" and not item["reused"] for item in tasks)
    assert len({first["sessionId"], *(item["sessionId"] for item in tasks)}) == 3
    client.patch(f"{API}/employees/analyst", json={"dispatchMode": "per_task"}).raise_for_status()
    restored = dispatch(state, client, admins[0], dispatchMode="per_group")
    second_group = dispatch(state, client, admins[1], dispatchMode="per_group")
    assert restored["reused"] and restored["sessionId"] == first["sessionId"]
    assert second_group["ok"] and second_group["sessionId"] != first["sessionId"]
    disk = EmployeeBindings(state.home)
    for group, project, result in zip(groups, projects, (first, second_group)):
        entry = disk.get(group, "analyst")
        assert entry.fixedSessionId == result["sessionId"]
        assert Path(entry.workspaceDir) == project / ".dsh-group" / "analyst"
        assert state.session(result["sessionId"]).header.cwd == entry.workspaceDir

    assert client.post(f"{API}/action", json={"action": "post", "group": groups[1], "text": "@分析员 请看分母"}).raise_for_status().json()["ok"]
    entry = EmployeeBindings(state.home).get(groups[1], "analyst")
    assert len(entry.sessionIds) == 2
    assert entry.fixedSessionId == second_group["sessionId"]

    client.put("/api/plugins/dsh-groupchat/enabled", json={"enabled": False}).raise_for_status()
    client.put("/api/plugins/dsh-groupchat/enabled", json={"enabled": True}).raise_for_status()
    assert dispatch(state, client, admins[0], dispatchMode="per_group")["sessionId"] == first["sessionId"]


def call_pipeline(state, client, sid, tool_name, **args):
    async def invoke():
        return await state.pipeline.execute(
            call_id="permission-test", name=tool_name, arguments=json.dumps(args), session_id=sid,
            cwd=state.session(sid).header.cwd,
        )
    return client.portal.call(invoke)


@pytest.mark.parametrize("scope,read_project,write_project", [
    ("isolated", False, False), ("read_project", True, False), ("write_project", True, True),
])
def test_employee_directory_permissions(app, tmp_path, scope, read_project, write_project):
    state, client = app
    project = tmp_path / "project"
    group = workspace(client, project)
    admin = supervisor(client, group)
    (project / "project.txt").write_text("project marker")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.txt").write_text("private marker")
    add_employee(client, workspaceScope=scope).raise_for_status()
    # Idle work enrollment via a human @ uses the employee's standing policy.
    client.post(f"{API}/action", json={"action": "post", "group": group, "text": "@analyst 核对资料"}).raise_for_status()
    binding = state.employee_bindings.get(group, "analyst")
    sid = binding.fixedSessionId
    employee = Path(binding.workspaceDir)
    assert not call_pipeline(state, client, sid, "write", path="own.txt", content="own marker").isError
    assert (employee / "own.txt").read_text() == "own marker"
    assert not call_pipeline(state, client, sid, "read", path="own.txt").isError
    parent = call_pipeline(state, client, sid, "read", path=str(project / "project.txt"))
    assert parent.isError is not read_project
    write = call_pipeline(state, client, sid, "write", path=str(project / "result.txt"), content="result")
    assert write.isError is not write_project
    assert (project / "result.txt").exists() is write_project
    assert call_pipeline(state, client, sid, "read", path=str(outside / "outside.txt")).isError
    assert call_pipeline(state, client, sid, "write", path=str(outside / "blocked.txt"), content="blocked").isError
    assert call_pipeline(state, client, sid, "write", path="AGENTS.md", content="override").isError
    assert call_pipeline(state, client, sid, "bash", command="echo must-not-run").isError
    assert call_pipeline(state, client, sid, "write", path="try.txt", content="x",
                         sandbox_permissions="danger-full-access", justification="try").isError

    other_employee = employee.parent / "other"
    other_employee.mkdir()
    (other_employee / "secret.txt").write_text("private marker")
    assert call_pipeline(state, client, sid, "read", path=str(other_employee / "secret.txt")).isError
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(employee / "outside-link"))
    else:
        (employee / "outside-link").symlink_to(outside, target_is_directory=True)
    assert call_pipeline(state, client, sid, "read", path="outside-link/outside.txt").isError
    results = call_pipeline(state, client, sid, "grep", path=str(project if read_project else employee), pattern="private marker")
    assert not results.isError and results.value["matches"] == []

    # Tool policy is independent of the plugin's mount and survives a host restart.
    client.put("/api/plugins/dsh-groupchat/enabled", json={"enabled": False}).raise_for_status()
    assert call_pipeline(state, client, sid, "read", path=str(outside / "outside.txt")).isError


def test_research_and_read_only_preset_cannot_write(app, tmp_path):
    state, client = app
    group = workspace(client, tmp_path / "project")
    admin = supervisor(client, group)
    add_employee(client, workspaceScope="write_project").raise_for_status()
    worker = dispatch(state, client, admin)["sessionId"]
    assert call_pipeline(state, client, worker, "write", path="research.txt", content="no").isError
    client.patch(f"{API}/employees/analyst", json={
        "permissionPreset": "read-only", "dispatchMode": "per_task",
    }).raise_for_status()
    client.post(f"{API}/action", json={"action": "post", "group": group, "text": "@分析员 核对资料"}).raise_for_status()
    binding = state.employee_bindings.get(group, "analyst")
    sid = binding.sessionIds[-1]
    assert sid != worker and sid not in binding.researchSessions
    assert call_pipeline(state, client, sid, "write", path="readonly.txt", content="no").isError
    assert EmployeeCatalog().get("analyst").config.permissionPreset == "read-only"


def test_fixed_employee_and_its_policy_survive_process_reconstruction(tmp_path, monkeypatch):
    monkeypatch.setenv("DSH_PERSONALITY_EMPLOYEES_DIR", str(tmp_path / "blueprints"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    home = tmp_path / "home"
    project = tmp_path / "project"

    def new_state():
        state = build_state(home)
        state.settings.provider = "mock"
        state.settings.model = "mock-echo"
        return state

    original = new_state()
    with TestClient(create_app(original)) as client:
        client.post("/api/plugins/install", json={"path": str(PLUGIN)}).raise_for_status()
        group = workspace(client, project)
        admin = supervisor(client, group)
        add_employee(client, workspaceScope="write_project").raise_for_status()
        sid = dispatch(original, client, admin)["sessionId"]
        assert call_pipeline(original, client, sid, "write", path="blocked.txt", content="x").isError

    restarted = new_state()
    with TestClient(create_app(restarted)) as client:
        assert restarted.employee_bindings.get(group, "analyst").fixedSessionId == sid
        assert call_pipeline(restarted, client, sid, "write", path="blocked.txt", content="x").isError
        response = dispatch(restarted, client, admin)
        assert response["ok"] and response["reused"] and response["sessionId"] == sid
        assert not (project / ".dsh-group" / "analyst" / "blocked.txt").exists()


def test_work_dispatch_requires_the_existing_group_approval(app, tmp_path):
    state, client = app
    group = workspace(client, tmp_path / "project")
    admin = supervisor(client, group)
    add_employee(client, workspaceScope="write_project").raise_for_status()
    denied = dispatch(state, client, admin, purpose="work", requirement="R1")
    assert not denied["ok"]
    assert not (tmp_path / "project" / ".dsh-group").exists()

    result = tool(state, client, admin, "groupchat_requirement", {
        "action": "convert", "requirement": "R1", "goal": "核对口径",
        "acceptance": "给出分母", "constraints": "保留原数据", "deliverable": "口径说明",
    })
    assert result["ok"]
    approved = client.post(f"{API}/action", json={"action": "approve", "group": group, "ticketId": "R1"})
    assert approved.raise_for_status().json()["ok"]
    launched = dispatch(state, client, admin, purpose="work", requirement="R1")
    assert launched["ok"]
    assert not call_pipeline(state, client, launched["sessionId"], "write", path="result.txt", content="x").isError


def test_roster_projects_joined_staff_and_can_leave_without_deleting_session(app, tmp_path):
    state, client = app
    project = tmp_path / "roster"
    group = workspace(client, project)
    add_employee(client).raise_for_status()
    client.post(f"{API}/employees/analyst/join", json={"group": group}).raise_for_status()

    def roster():
        return client.get(f"{API}/state").raise_for_status().json()

    joined = next(room for room in roster()["groups"] if room["key"] == group)["employeeMembers"]
    assert joined == [{"employeeId": "analyst", "sessionId": None, "sessionIds": [], "busy": False, "online": False}]
    assert "prompt" not in roster()["employees"][0]

    command = {"group": group, "employeeId": "analyst"}
    result = client.post(f"{API}/action", json={**command, "action": "employee-new-session"}).raise_for_status().json()
    sid = result["sessionId"]
    assert not state.session(sid).events
    member = next(room for room in roster()["groups"] if room["key"] == group)["employeeMembers"][0]
    assert member["sessionId"] == sid and not member["online"]
    client.post(f"{API}/action", json={**command, "action": "employee-leave"}).raise_for_status()
    assert next(room for room in roster()["groups"] if room["key"] == group)["employeeMembers"] == []
    assert client.get(f"/api/sessions/{sid}").status_code == 200
    assert not state.employee_bindings.for_session(sid).active
    assert client.post(f"{API}/action", json={**command, "action": "employee-new-session"}).status_code == 404
