"""End-to-end plug/unplug verification for the external dsh-groupchat plugin.

Proves strict pluggability:
1. Core system has zero groupchat tools/routes before installation.
2. Installing plugins/dsh-groupchat dynamically mounts 6 tools, SSE/HTTP routes,
   requirement ticket lifecycle, workspace rename sync, and pre-execute gate.
3. Disabling or uninstalling removes every tool, listener, gate, and route cleanly
   with zero residual impact on core system operation.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dsh.contracts import ToolRunContext
from dsh.server.app import create_app
from dsh.server.state import build_state
from dsh.tools.bash import PwshTool

PLUGIN_SRC = Path(__file__).resolve().parents[2] / "plugins" / "dsh-groupchat"
GROUPCHAT_TOOLS = (
    "groupchat_post",
    "groupchat_read",
    "groupchat_members",
    "groupchat_nick",
    "groupchat_requirement",
    "groupchat_dispatch",
)


def test_groupchat_full_lifecycle_and_clean_unplug(tmp_path: Path) -> None:
    assert (PLUGIN_SRC / "dsh-plugin.json").is_file()
    state = build_state(tmp_path)
    app = create_app(state)

    with TestClient(app) as client:
        # 1. Before installation: zero groupchat footprint in core host
        for tool_name in GROUPCHAT_TOOLS:
            assert state.registry.resolve(tool_name) is None
        assert client.get("/api/plugins/dsh-groupchat/state").status_code == 404

        # Create a workspace so a project group will be auto-populated
        ws_dir = tmp_path / "demo-project"
        ws_dir.mkdir()
        ws_res = client.post("/api/workspaces", json={"rootPath": str(ws_dir), "name": "DemoProj"})
        assert ws_res.status_code == 200
        ws_id = ws_res.json()["workspace"]["id"]

        # 2. Hot-install plugin from local directory
        install = client.post("/api/plugins/install", json={"path": str(PLUGIN_SRC)})
        assert install.status_code == 200, install.text
        plugin_meta = install.json()["plugin"]
        assert plugin_meta["id"] == "dsh-groupchat"
        assert plugin_meta["runtimeStatus"] == "loaded"
        assert plugin_meta["backendLoaded"] is True
        assert plugin_meta["uiAssetUrl"] == "/api/plugins/dsh-groupchat/ui/ui.html"

        # All 6 tools are now registered
        for tool_name in GROUPCHAT_TOOLS:
            assert state.registry.resolve(tool_name) is not None

        # UI asset is served directly from plugin dir
        ui_res = client.get("/api/plugins/dsh-groupchat/ui/ui.html")
        assert ui_res.status_code == 200
        assert "群聊" in ui_res.text

        # State endpoint shows workspace group + global group
        gc_state = client.get("/api/plugins/dsh-groupchat/state")
        assert gc_state.status_code == 200
        payload = gc_state.json()
        assert payload["ok"] is True
        groups_by_key = {g["key"]: g for g in payload["groups"]}
        assert "__global__" in groups_by_key
        assert ws_id in groups_by_key
        assert groups_by_key[ws_id]["name"] == "DemoProj"

        # Rename group syncs workspace title
        ren = client.post(
            "/api/plugins/dsh-groupchat/action",
            json={"action": "rename", "group": ws_id, "name": "RenamedProj"},
        )
        assert ren.status_code == 200
        assert ren.json()["ok"] is True
        ws_after = state.workspaces.get(ws_id)
        assert ws_after is not None and ws_after.name == "RenamedProj"

        # Human posting a requirement creates ticket R1 and auto-creates 群管理
        post_req = client.post(
            "/api/plugins/dsh-groupchat/action",
            json={"action": "post", "group": ws_id, "text": "请帮我修复登录页面的验证码刷新问题"},
        )
        assert post_req.status_code == 200
        assert post_req.json()["ok"] is True

        gc_after_post = client.get("/api/plugins/dsh-groupchat/state").json()
        proj = {g["key"]: g for g in gc_after_post["groups"]}[ws_id]
        assert proj["openRequirementId"] == "R1"
        assert len(proj["requirements"]) == 1
        assert proj["requirements"][0]["status"] == "new"
        sup_members = [m for m in proj["members"] if m.get("role") == "supervisor"]
        assert len(sup_members) == 1
        sup_sid = sup_members[0]["id"]

        # Supervisor converts R1 -> awaiting, then user manually approves -> approved
        req_tool = state.registry.resolve("groupchat_requirement")
        dispatch_tool = state.registry.resolve("groupchat_dispatch")
        assert req_tool is not None and dispatch_tool is not None

        sup_ctx = ToolRunContext(
            session_id=sup_sid,
            call_id="call-req-1",
            name="groupchat_requirement",
            arguments={},
            cwd=str(ws_dir),
        )

        # Before approval, dispatch work must be rejected
        pre_dispatch = asyncio.run(
            dispatch_tool.execute({"purpose": "work", "requirement": "R1", "task": "修登录"}, sup_ctx)
        )
        assert pre_dispatch["ok"] is False

        # Pre-execute waterfall gate also blocks supervisor mutating tools while ticket is 'new'
        bash_tool = state.registry.resolve("bash")
        if bash_tool is not None:
            gate_verdict = asyncio.run(state._enforce_tool_policy(bash_tool, {"command": "echo hi"}, sup_ctx))
            assert isinstance(gate_verdict, str) and "待转化" in gate_verdict

        converted = asyncio.run(
            req_tool.execute(
                {
                    "action": "convert",
                    "requirement": "R1",
                    "goal": "修复登录页验证码刷新异常",
                    "acceptance": "点击刷新按钮重新拉取验证码\n无控制台报错",
                    "constraints": "不改动后端鉴权接口",
                    "deliverable": "前端登录组件修复",
                },
                sup_ctx,
            )
        )
        assert converted["ok"] is True
        assert converted["ticket"]["status"] == "awaiting"

        # User clicks Approve
        app_res = client.post(
            "/api/plugins/dsh-groupchat/action",
            json={"action": "approve", "group": ws_id, "ticketId": "R1"},
        )
        assert app_res.status_code == 200
        assert app_res.json()["ok"] is True

        # Now supervisor dispatch succeeds
        dispatched = asyncio.run(
            dispatch_tool.execute({"purpose": "work", "requirement": "R1", "task": "修复验证码刷新", "name": "前端小助手"}, sup_ctx)
        )
        assert dispatched["ok"] is True
        assert dispatched["nick"] == "前端小助手"

        # Global group add/remove member
        worker_sid = dispatched["sessionId"]
        add_g = client.post(
            "/api/plugins/dsh-groupchat/action",
            json={"action": "add-member", "group": "__global__", "sessionId": worker_sid},
        )
        assert add_g.status_code == 200 and add_g.json()["ok"] is True
        rm_g = client.post(
            "/api/plugins/dsh-groupchat/action",
            json={"action": "remove-member", "group": "__global__", "sessionId": worker_sid},
        )
        assert rm_g.status_code == 200 and rm_g.json()["ok"] is True

        # 3. Disable plugin: every tool, gate, and route vanishes immediately
        dis = client.put("/api/plugins/dsh-groupchat/enabled", json={"enabled": False})
        assert dis.status_code == 200
        assert dis.json()["plugin"]["enabled"] is False
        for tool_name in GROUPCHAT_TOOLS:
            assert state.registry.resolve(tool_name) is None
        assert client.get("/api/plugins/dsh-groupchat/state").status_code == 404

        # Core host still works seamlessly after disabling
        core_sess = client.post("/api/sessions", json={"title": "CoreStillWorks", "cwd": str(ws_dir)})
        assert core_sess.status_code == 200

        # 4. Re-enable -> Uninstall cleanly
        re_en = client.put("/api/plugins/dsh-groupchat/enabled", json={"enabled": True})
        assert re_en.status_code == 200
        assert re_en.json()["plugin"]["enabled"] is True
        assert client.get("/api/plugins/dsh-groupchat/state").status_code == 200

        un = client.delete("/api/plugins/dsh-groupchat")
        assert un.status_code == 200
        assert un.json()["ok"] is True
        for tool_name in GROUPCHAT_TOOLS:
            assert state.registry.resolve(tool_name) is None
        assert client.get("/api/plugins/dsh-groupchat/state").status_code == 404
        assert not (tmp_path / "plugins" / "dsh-groupchat").exists()


def test_groupchat_approval_gate_and_rooms_survive_restart(tmp_path: Path) -> None:
    endpoint = "/api/plugins/dsh-groupchat"
    workspace = tmp_path / "project"
    workspace.mkdir()

    def open_host():
        state = build_state(tmp_path / "home")
        state.settings.provider = "mock"
        state.settings.model = "mock-echo"
        return state, TestClient(create_app(state))

    def post(client, text):
        response = client.post(endpoint + "/action", json={"group": group_id, "action": "post", "text": text})
        assert response.status_code == 200 and response.json()["ok"]
        return response.json()["id"]

    def room(client):
        return next(group for group in client.get(endpoint + "/state").json()["groups"] if group["key"] == group_id)

    state, client = open_host()
    with client:
        group_id = client.post("/api/workspaces", json={"rootPath": str(workspace), "name": "Project"}).json()["workspace"]["id"]
        client.post("/api/plugins/install", json={"path": str(PLUGIN_SRC)}).raise_for_status()
        first_id = post(client, "请整理项目的交付清单")
        supervisor = next(member["id"] for member in room(client)["members"] if member["role"] == "supervisor")
        ctx = ToolRunContext(
            session_id=supervisor, call_id="test-gate", name="groupchat_requirement", arguments={}, cwd=str(workspace),
        )
        requirement = state.registry.resolve("groupchat_requirement")
        core = requirement._core

        async def allowed():
            return "allowed"

        async def verdict(name):
            return await core.tool_gate({"sessionId": supervisor, "toolName": name}, allowed)

        for _ in range(3):
            assert "禁止" in asyncio.run(verdict("pwsh"))
        assert asyncio.run(verdict("read")) == "allowed"

        result = asyncio.run(requirement.execute({"action": "convert", "requirement": "R1", "goal": "交付清单"}, ctx))
        assert result["ticket"]["status"] == "awaiting"
        assert "等待认可" in asyncio.run(verdict("pwsh"))
        deny = asyncio.run(state._enforce_tool_policy(PwshTool(), {"command": "Write-Output fixture"}, ctx))
        assert deny is not None and "用户认可前" in deny
        for text in ("好的", "可以吗？", "不同意", "认可需求 R2"):
            post(client, text)
            assert room(client)["requirements"][0]["status"] == "awaiting"
        before = room(client)

    state, client = open_host()
    with client:
        recovered = room(client)
        assert [message["id"] for message in recovered["messages"]] == [message["id"] for message in before["messages"]]
        assert recovered["messages"][0]["id"] == first_id
        assert recovered["requirements"] == before["requirements"]
        assert any(member["id"] == supervisor and member["role"] == "supervisor" for member in recovered["members"])

        core = state.registry.resolve("groupchat_requirement")._core
        assert "等待认可" in asyncio.run(verdict("pwsh"))
        new_id = post(client, "认可需求 R1")
        assert new_id not in {message["id"] for message in before["messages"]}
        assert room(client)["requirements"][0]["status"] == "approved"
        assert asyncio.run(verdict("pwsh")) == "allowed"


def test_uninstall_and_restart_leave_core_chat_operational(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "host"
    monkeypatch.setenv("DSH_PERSONALITY_EMPLOYEES_DIR", str(tmp_path / "missing-employee-catalog"))

    with TestClient(create_app(build_state(home))) as client:
        client.post("/api/plugins/install", json={"path": str(PLUGIN_SRC)}).raise_for_status()
        assert client.get("/api/plugins/dsh-groupchat/state").status_code == 200
        client.delete("/api/plugins/dsh-groupchat").raise_for_status()
        assert client.get("/api/plugins/dsh-groupchat/state").status_code == 404

    # Leftover plugin data must not be read when the core host starts alone.
    bindings = home / "storages" / "groupchat_employees.json"
    bindings.parent.mkdir(parents=True, exist_ok=True)
    bindings.write_text("corrupt fixture", encoding="utf-8")

    state = build_state(home)
    with TestClient(create_app(state)) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/plugins/dsh-groupchat/state").status_code == 404
        assert all(state.registry.resolve(name) is None for name in GROUPCHAT_TOOLS)
        result = client.post("/api/sessions", json={"provider": "mock", "model": "mock-echo"})
        result.raise_for_status()
        sid = result.json()["session"]["header"]["id"]
        result = client.post(f"/api/sessions/{sid}/messages", json={"text": "core remains available"})
        assert result.status_code == 202
        client.portal.call(state.wait_idle, sid)
        events = client.get(f"/api/sessions/{sid}").json()["events"]
        assert any(e["type"] == "assistant/message" for e in events)
        assert [e["data"]["reason"]["kind"] for e in events if e["type"] == "turn/end"] == ["completed"]
