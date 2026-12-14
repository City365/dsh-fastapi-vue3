"""Exercise run_code through the same scoped pipeline as a session agent."""

import asyncio
import json

import pytest

from dsh.contracts import ToolDefinition, TurnStartData
from dsh.server.state import build_state


@pytest.fixture
async def runtime(tmp_path):
    host = build_state(tmp_path / "home")
    session = host.create_session(provider="mock", cwd=str(tmp_path), agent_preset="ptc")
    agent = host.agent_for(session.id)
    try:
        yield host, session, agent
    finally:
        await host.close_async()


async def program(runtime, code, signal=None, **args):
    _, session, agent = runtime
    return await agent._pipeline.execute(
        name="run_code", call_id="root", arguments=json.dumps(dict(description="test", code=code, **args)),
        session_id=session.id, cwd=session.header.cwd, signal=signal,
    )


async def test_only_entry_is_directly_callable_and_sdk_is_scoped(runtime):
    host, session, agent = runtime
    schemas = agent._effective_schemas()
    assert [t.name for t in schemas] == ["run_code"]
    prompt = agent._assemble_prompt(schemas)
    assert "declare const tools" in prompt and '"read"(args:' in prompt
    assert '"team_task_create"(args:' not in prompt
    denied = await agent._pipeline.execute(
        name="read", call_id="direct", arguments="{}", session_id=session.id)
    assert denied.error.info.code == "UNKNOWN_TOOL"
    result = await program(runtime, "inspect(typeof process,typeof tools.run_code,typeof tools.team_task_create)")
    assert result.value["output"].strip() == "undefined undefined undefined"
    other = host.create_session(provider="mock", agent_preset="standard")
    assert "run_code" not in [t.name for t in host.agent_for(other.id)._effective_schemas()]


async def test_typed_nested_values_logged_once_but_only_inspect_in_context(runtime, tmp_path):
    _, session, _ = runtime
    (tmp_path / "data").write_text("PRIVATE_MARKER\n" * 500)
    result = await program(runtime, """
      const read = await tools.read({path:"data"})
      const n:number = read.totalLines
      inspect(n)
      try {await tools.read({path:"missing"})} catch(e) {inspect(e.toolName,e.code)}
      return read
    """)
    assert result.content[0].text.strip() == "500\nread FS_NOT_FOUND"
    assert not session.derive_messages()
    settled = [e.data for e in session.events if e.type == "tool/ptc-dispatch"]
    assert [e["subCallId"] for e in settled] == ["root:ptc:1", "root:ptc:2"]
    assert "PRIVATE_MARKER" in settled[0]["content"][0]["text"]
    assert settled[1]["error"]["code"] == "FS_NOT_FOUND"


async def pending(host, session):
    async with asyncio.timeout(6):
        while not (rows := host.permissions.list_pending(session.id)):
            await asyncio.sleep(.01)
        return rows[0]


async def test_outer_escalation_does_not_authorize_nested_write(runtime, tmp_path):
    host, session, _ = runtime
    host.permissions.set_preset(session.id, "read-only")
    session.append("turn/start", TurnStartData(turn=1))
    task = asyncio.create_task(program(runtime, """
        await tools.write({path:"denied.txt",content:"no",sandbox_permissions:"workspace-write",justification:"write"})
    """, sandbox_permissions="workspace-write", justification="program"))
    first = await pending(host, session)
    assert first["callId"] == "root"
    host.permissions.resolve(session.id, first["id"], "allow_once")
    second = await pending(host, session)
    assert second["callId"] == "root:ptc:1" and second["id"] != first["id"]
    host.permissions.resolve(session.id, second["id"], "deny")
    assert (await task).isError and not (tmp_path / "denied.txt").exists()
    assert host.permissions.get_preset(session.id) == "read-only"
    assert sum(e.type == "approval/decided" for e in session.events) == 2


@pytest.mark.parametrize("mode", ["user", "policy"])
async def test_cancel_pending_approval_settles_once(runtime, tmp_path, mode):
    host, session, _ = runtime
    host.permissions.set_preset(session.id, "read-only")
    session.append("turn/start", TurnStartData(turn=1))
    signal = asyncio.Event()
    task = asyncio.create_task(program(runtime, """
      await tools.write({path:"blocked",content:"x",sandbox_permissions:"workspace-write",justification:"test"})
    """, signal))
    await pending(host, session)
    if mode == "user":
        signal.set()
    else:
        host.permissions.set_preset(session.id, "workspace-write")
    result = await asyncio.wait_for(task, 5)
    assert result.isError and not host.permissions.list_pending(session.id)
    assert not (tmp_path / "blocked").exists()
    assert [e.type for e in session.events if e.type.startswith("tool/ptc")] == [
        "tool/ptc-dispatch-start", "tool/ptc-dispatch"]
    assert sum(e.type == "approval/decided" for e in session.events) == 1


async def test_retained_bindings_isolated_reset_and_no_replay(runtime, tmp_path):
    host, session, _ = runtime
    r = await program(runtime, """
      const data = await tools.read({path:"source.txt"}).catch(()=>({totalLines:42}))
      const sum = (x:number)=>data.totalLines+x
    """)
    assert not r.isError
    assert (await program(runtime, "inspect(sum(5))")).value["output"] == "47\n"
    assert sum(e.type == "tool/ptc-dispatch" for e in session.events) == 1
    other = host.create_session(provider="mock", cwd=str(tmp_path), agent_preset="ptc")
    other_result = await program((host, other, host.agent_for(other.id)), "inspect(typeof sum)")
    assert other_result.value["output"] == "undefined\n"
    host.permissions.set_preset(session.id, "read-only")
    assert (await program(runtime, "inspect(typeof sum)")).value["output"] == "undefined\n"
    await program(runtime, "const beforeCrash=7")
    failed = await program(runtime, 'inspect("partial"); throw Error("broken")')
    assert failed.error.info.code == "CODE_RUN_FAILED" and "partial" in failed.error.message
    assert (await program(runtime, "inspect(typeof beforeCrash)")).value["output"] == "undefined\n"


async def test_parallel_reads_exclusive_barrier_and_identities(runtime):
    host, session, agent = runtime
    order = []
    both = asyncio.Event()

    class Probe(ToolDefinition):
        name = "probe"
        parameters = {"type": "object", "properties": {"index": {"type": "integer"}}}

        def is_concurrency_safe(self, args):
            return args["index"] != 3

        async def execute(self, args, exec_ctx):
            n = args["index"]
            assert exec_ctx.root_call_id == "root" and exec_ctx.call_id == f"root:ptc:{n}"
            order.append(n)
            if n == 1:
                await asyncio.wait_for(both.wait(), 3)
            if n == 2:
                both.set()
            order.append(-n)
            return n

    host.registry.register(Probe())
    agent._effective_schemas()
    result = await program(runtime, "inspect(await Promise.all([1,2,3,4].map(index=>tools.probe({index}))))")
    assert result.value["output"] == "[1,2,3,4]\n"
    assert order == [1, 2, -2, -1, 3, -3, 4, -4]
    assert len([e for e in session.events if e.type == "tool/ptc-dispatch"]) == 4


async def test_pending_limit_and_timeout_are_terminal(runtime):
    host, session, _ = runtime
    result = await program(runtime, """
      try {await Promise.all(Array.from({length:129},()=>tools.read({path:'missing'})))}
      catch(e){inspect('caught')}
    """)
    assert result.error.info.code == "CODE_RUN_FAILED"
    assert "limit" in result.error.message and not session.events
    timeout = await asyncio.wait_for(program(runtime, "while(true){}", timeoutMs=500), 5)
    assert timeout.error.info.code == "CODE_RUN_FAILED"
    assert not host.ptc_workers


async def test_output_limit_preserves_completed_effect(runtime, tmp_path):
    res = await program(runtime, """
      inspect("x".repeat(70000))
      await tools.write({path:"done",content:"once"})
    """)
    assert not res.isError and res.meta["outputTruncated"]
    assert (tmp_path / "done").read_text() == "once"
    assert sum(e.type == "tool/ptc-dispatch" for e in runtime[1].events) == 1


async def test_unloaded_tool_cannot_be_replaced_midstep(runtime):
    host, _, agent = runtime

    class Plugin(ToolDefinition):
        name = "temporary"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, args, exec_ctx):
            return "replacement"

    dispose = host.registry.register(Plugin())
    agent._effective_schemas()
    dispose()
    host.registry.register(Plugin())
    result = await program(runtime, "inspect(await tools.temporary({}))")
    assert result.isError and "UNKNOWN_TOOL" in result.error.message
    agent._effective_schemas()
    assert (await program(runtime, "inspect(await tools.temporary({}))")).value["output"] == "replacement\n"


async def test_image_is_explicitly_inspected_and_not_returned_as_base64(runtime, tmp_path):
    import base64

    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    (tmp_path / "pixel.png").write_bytes(base64.b64decode(png))
    first = await program(runtime, 'const pixel=await tools.read_image({path:"pixel.png"});inspect(pixel.width)')
    assert len(first.content) == 1 and first.content[0].text.strip() == "1"
    second = await program(runtime, "inspect({pixel})")
    assert png not in second.content[0].text
    assert [b.type for b in second.content] == ["text", "image"]
    assert second.content[1].attachment.width == 1


async def test_restart_does_not_restore_variables_or_start_effects(tmp_path):
    home = tmp_path / "home"
    host = build_state(home)
    session = host.create_session(provider="mock", cwd=str(tmp_path), agent_preset="ptc")
    sid = session.id
    try:
        result = await program((host, session, host.agent_for(sid)), """
          const saved = 99
          await tools.write({path:'restart.txt',content:'once'})
        """)
        assert not result.isError
    finally:
        await host.close_async()
    assert not host.ptc_workers
    host = build_state(home)
    try:
        session = host.session(sid)
        agent = host.agent_for(sid)
        assert [t.name for t in agent._effective_schemas()] == ["run_code"]
        assert (await program((host, session, agent), "inspect(typeof saved)")).value["output"] == "undefined\n"
        assert sum(e.type == "tool/ptc-dispatch" for e in session.events) == 1
        assert not session.derive_messages()
    finally:
        await host.close_async()
