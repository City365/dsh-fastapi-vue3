"""Regression tests for Stage 1: Agent preset end-to-end persistence and enforcement."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dsh.contracts import ToolRunContext, create_user_message, TextBlock
from dsh.server.app import create_app
from dsh.server.state import build_state
from dsh.tools.bash import PwshTool
from dsh.tools.persistent_shell import default_minimal_shell_tool_name
from dsh.tools.read_image import ReadImageTool


def test_create_session_persists_agent_preset_via_rest(tmp_path: Path) -> None:
    state = build_state(home=tmp_path / "home")
    app = create_app(state)
    client = TestClient(app)
    assert client.post("/api/workspaces", json={"rootPath": str(tmp_path)}).status_code == 200

    res = client.post(
        "/api/sessions",
        json={"cwd": str(tmp_path), "provider": "mock", "model": "mock-echo", "agentPreset": "minimal"},
    )
    assert res.status_code == 200
    snap = res.json()["session"]
    assert snap["header"]["agentPreset"] == "minimal"

    # Unknown preset fails loud with 400 PRESET_NOT_FOUND
    bad = client.post(
        "/api/sessions",
        json={"cwd": str(tmp_path), "provider": "mock", "model": "mock-echo", "agentPreset": "does-not-exist"},
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "PRESET_NOT_FOUND"


@pytest.mark.asyncio
async def test_minimal_preset_restricts_tools_and_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"

    minimal_session = state.create_session(
        cwd=str(tmp_path),
        provider="mock",
        model="mock-echo",
        agent_preset="minimal",
    )
    standard_session = state.create_session(
        cwd=str(tmp_path),
        provider="mock",
        model="mock-echo",
        agent_preset="standard",
    )

    minimal_agent = state.agent_for(minimal_session.id)
    standard_agent = state.agent_for(standard_session.id)

    minimal_schemas = minimal_agent._effective_schemas()
    minimal_tools = {getattr(s, "name", None) for s in minimal_schemas}
    standard_tools = {getattr(s, "name", None) for s in standard_agent._effective_schemas()}

    expected_shell = default_minimal_shell_tool_name()
    assert minimal_tools == {expected_shell, "read_image"}
    shell_schema = next(s for s in minimal_schemas if getattr(s, "name", None) == expected_shell)
    assert "State is persistent across command calls and discussions with the user." in shell_schema.description
    assert {"read", "write", "edit", expected_shell, "read_image"}.issubset(standard_tools)
    if sys.platform == "win32":
        assert "bash" not in standard_tools
        assert "apply_patch" not in standard_tools
        schemas = standard_agent._effective_schemas()
        assert [schema.name for schema in schemas] == sorted(standard_tools)

        pwsh = next(schema for schema in schemas if schema.name == "pwsh")
        assert "timeoutMs" in pwsh.parameters["properties"]
        assert isinstance(standard_agent._tools.resolve("pwsh"), PwshTool)
        with monkeypatch.context() as patch:
            patch.setattr("dsh.tools.bash.shutil.which", lambda executable: executable if executable == "bash" else None)
            result = await standard_agent._pipeline.execute(
                call_id="missing-powershell",
                name="pwsh",
                arguments=json.dumps({"description": "Print a test marker", "command": "unused"}),
                session_id=standard_session.id,
                cwd=str(tmp_path),
            )
            assert result.isError
            assert result.error.info.code == "SHELL_UNAVAILABLE"
        for name in ("bash", "apply_patch"):
            assert standard_agent._tools.resolve(name) is None
            assert state.registry.resolve(name) is not None
            result = await standard_agent._pipeline.execute(
                call_id=f"rejected-{name}",
                name=name,
                arguments="{}",
                session_id=standard_session.id,
                cwd=str(tmp_path),
            )
            assert result.isError

        for preset_id in ("ptc", "cordis"):
            session = state.create_session(cwd=str(tmp_path), agent_preset=preset_id)
            other_tools = {schema.name for schema in state.agent_for(session.id)._effective_schemas()}
            if preset_id == "ptc":
                assert other_tools == {"run_code"}
                bindings = state.agent_for(session.id)._tools.entry.bound
                assert {"bash", "apply_patch"}.issubset(bindings)
                assert "pwsh" not in bindings
            else:
                assert {"bash", "apply_patch"}.issubset(other_tools)
            assert "pwsh" not in other_tools

        # Standard reads the live host registry after the Agent is created.
        class LocalPluginTool(ReadImageTool):
            name = "audit_temp_plugin"

        dispose = state.registry.register(LocalPluginTool())
        assert standard_agent._effective_schemas()[1].name == "audit_temp_plugin"
        assert standard_agent._tools.resolve("audit_temp_plugin") is not None
        dispose()
        assert standard_agent._tools.resolve("audit_temp_plugin") is None
        assert [schema.name for schema in standard_agent._effective_schemas()] == sorted(standard_tools)

    minimal_prompt = minimal_agent._assemble_prompt(minimal_agent._effective_schemas())
    assert "You are a helpful software engineer assistant." in minimal_prompt
    assert "Environment:" not in minimal_prompt
    assert "Workspace instructions" not in minimal_prompt

    # Policy gate rejects out-of-preset tool execution even under danger-full-access
    write_tool = state.registry.resolve("write")
    assert write_tool is not None
    exec_ctx = ToolRunContext(
        session_id=minimal_session.id,
        call_id="call_preset_deny",
        name="write",
        arguments={"path": "hello.txt", "content": "nope"},
        cwd=str(tmp_path),
    )
    denied = await state._enforce_tool_policy(
        write_tool,
        {"path": "hello.txt", "content": "nope"},
        exec_ctx,
    )
    assert denied is not None
    assert "minimal" in denied

    # Allowed tool in minimal preset passes preset check
    read_image_tool = state.registry.resolve("read_image")
    assert read_image_tool is not None
    read_ctx = ToolRunContext(
        session_id=minimal_session.id,
        call_id="call_preset_allow",
        name="read_image",
        arguments={"path": "pic.png"},
        cwd=str(tmp_path),
    )
    allowed = await state._enforce_tool_policy(
        read_image_tool,
        {"path": "pic.png"},
        read_ctx,
    )
    assert allowed is None

    # Running a turn records the minimal system prompt head on the session log
    minimal_agent.enqueue(create_user_message([TextBlock(text="hello minimal")]))
    await minimal_agent.run()
    head_sys = minimal_session.head_system_text()
    assert head_sys is not None
    assert head_sys.startswith("You are a helpful software engineer assistant.")
    await state.close_async()


@pytest.mark.asyncio
async def test_minimal_preset_persistent_shell_retains_state_and_isolates_sessions(tmp_path: Path) -> None:
    """01 parity: minimal preset mounts a persistent shell that retains cwd/env across calls and turns."""
    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"
    workdir = tmp_path / "workspace"
    subdir = workdir / "persistent-state"
    subdir.mkdir(parents=True)

    shell_name = default_minimal_shell_tool_name()
    try:
        sess_a = state.create_session(
            cwd=str(workdir),
            provider="mock",
            model="mock-echo",
            agent_preset="minimal",
        )
        sess_b = state.create_session(
            cwd=str(workdir),
            provider="mock",
            model="mock-echo",
            agent_preset="minimal",
        )
        agent_a = state.agent_for(sess_a.id)
        agent_b = state.agent_for(sess_b.id)

        if sys.platform == "win32":
            setup_cmd = f"Set-Location '{subdir}'; $env:DSH_MINIMAL_STATE = 'PERSISTED'; $localVar = 'KEEP_ME'"
            read_cmd = 'Write-Output "$($env:DSH_MINIMAL_STATE):$($localVar):$((Get-Location).Path)"'
            other_cmd = 'Write-Output "OTHER:$($env:DSH_MINIMAL_STATE):$((Get-Location).Path)"'
            exit_cmd = "exit 0"
        else:
            setup_cmd = f"cd '{subdir}' && export DSH_MINIMAL_STATE=PERSISTED && localVar=KEEP_ME"
            read_cmd = 'printf "%s:%s:%s\\n" "$DSH_MINIMAL_STATE" "$localVar" "$PWD"'
            other_cmd = 'printf "OTHER:%s:%s\\n" "$DSH_MINIMAL_STATE" "$PWD"'
            exit_cmd = "exit 0"

        # Call 1: mutate cwd, env var, and shell variable in session A
        res1 = await agent_a._pipeline.execute(
            call_id="c1",
            name=shell_name,
            arguments=json.dumps({"command": setup_cmd}),
            session_id=sess_a.id,
            cwd=str(workdir),
        )
        assert not res1.isError

        # Call 2: verify state persists across tool calls in session A
        res2 = await agent_a._pipeline.execute(
            call_id="c2",
            name=shell_name,
            arguments=json.dumps({"command": read_cmd}),
            session_id=sess_a.id,
            cwd=str(workdir),
        )
        assert not res2.isError
        out2 = res2.content[0].text
        assert "PERSISTED:KEEP_ME:" in out2
        assert "persistent-state" in out2

        # Run a full conversation turn on session A and verify shell state still persists afterwards
        agent_a.enqueue(create_user_message([TextBlock(text="turn after shell state")]))
        await agent_a.run()

        res3 = await agent_a._pipeline.execute(
            call_id="c3",
            name=shell_name,
            arguments=json.dumps({"command": read_cmd}),
            session_id=sess_a.id,
            cwd=str(workdir),
        )
        assert not res3.isError
        out3 = res3.content[0].text
        assert "PERSISTED:KEEP_ME:" in out3
        assert "persistent-state" in out3

        # Session B has an isolated shell (no env leak, still at root workspace)
        res_b = await agent_b._pipeline.execute(
            call_id="cb1",
            name=shell_name,
            arguments=json.dumps({"command": other_cmd}),
            session_id=sess_b.id,
            cwd=str(workdir),
        )
        assert not res_b.isError
        out_b = res_b.content[0].text
        assert "PERSISTED" not in out_b
        assert "persistent-state" not in out_b

        # Explicit exit resets the persistent shell cleanly; next call starts fresh in workspace
        res_exit = await agent_a._pipeline.execute(
            call_id="c4",
            name=shell_name,
            arguments=json.dumps({"command": exit_cmd}),
            session_id=sess_a.id,
            cwd=str(workdir),
        )
        assert not res_exit.isError
        assert "was reset" in res_exit.content[0].text

        res_after_reset = await agent_a._pipeline.execute(
            call_id="c5",
            name=shell_name,
            arguments=json.dumps({"command": other_cmd}),
            session_id=sess_a.id,
            cwd=str(workdir),
        )
        assert not res_after_reset.isError
        assert "PERSISTED" not in res_after_reset.content[0].text
        assert "persistent-state" not in res_after_reset.content[0].text
    finally:
        await state.close_async()
        assert not state.persistent_shells.has_live_shell(sess_a.id)
        assert not state.persistent_shells.has_live_shell(sess_b.id)
