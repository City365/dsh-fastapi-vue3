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


@pytest.mark.parametrize("mode,persist,expected", [
    ("per-call", False, "undefined"),
    ("vm-script", False, "undefined"),
    ("vm-script", True, "number"),
    ("persistent-in-memory", False, "number"),
])
async def test_node_modes_use_pinned_runtime(runtime, monkeypatch, mode, persist, expected):
    monkeypatch.setenv("DSH_PTC_EXECUTION_MODE", mode)
    monkeypatch.setenv("DSH_PTC_SCRIPT_PERSISTENCE", "1" if persist else "0")
    host, session, _ = runtime
    host.permissions.set_preset(session.id, "read-only")
    result = await program(runtime, """
      const path = await import('node:path')
      const size: number = 45
      inspect(path.basename('demo/node-ok'),Object.keys((await import('node:process')).env).length)
    """)
    assert not result.isError, result.content
    assert result.meta["sandbox"]["mode"] == "read-only"
    assert result.value["output"].strip() == "node-ok 0"
    next_result = await program(runtime, "inspect(typeof size)")
    assert next_result.value["output"].strip() == expected


async def test_vm_script_write_boundary_and_cwd(runtime, tmp_path, monkeypatch):
    monkeypatch.setenv("DSH_PTC_EXECUTION_MODE", "vm-script")
    host, session, _ = runtime
    workspace = tmp_path / "work"
    workspace.mkdir()
    scoped = host.create_session(provider="mock", cwd=str(workspace), agent_preset="ptc")
    target = (host, scoped, host.agent_for(scoped.id))
    host.permissions.set_preset(scoped.id, "workspace-write")
    result = await program(target, """
      const fs=await import("node:fs/promises")
      await fs.writeFile("inside.txt","allowed")
      try { await fs.writeFile("../outside.txt","denied") } catch(e) { inspect(e.code) }
    """)
    assert not result.isError, result.content
    assert (workspace/"inside.txt").read_text() == "allowed"
    assert not (tmp_path/"outside.txt").exists()
    host.permissions.set_preset(scoped.id, "read-only")
    result = await program(target, """
      const fs=await import("node:fs/promises")
      try {await fs.writeFile("inside.txt","denied")} catch(e){inspect(e.code)}
    """)
    assert not result.isError and result.value["output"].strip() in {"EPERM", "EACCES"}
    assert (workspace/"inside.txt").read_text() == "allowed"


PNG_SAMPLE = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="


@pytest.mark.parametrize("mode", ["vm-script", "quickjs"])
async def test_mixed_mcp_images_are_lazy_and_deduplicated(runtime, monkeypatch, mode):
    host, session, agent = runtime
    monkeypatch.setenv("DSH_PTC_EXECUTION_MODE", mode)
    monkeypatch.setenv("DSH_PTC_SCRIPT_PERSISTENCE", "1")
    host.mcp.upsert_server(dict(id="fixture", name="fixture", transport="http", url="http://127.0.0.1",
                                tools=[{"name": "frame", "inputSchema": {"type": "object"}}]))
    calls = []

    async def serve(*args, **kwargs):
        calls.append(args)
        pic = {"type": "image", "mimeType": "image/png", "data": PNG_SAMPLE}
        return {"content": [{"type": "text", "text": "begin"}, pic, {"type": "text", "text": "end"}, pic]}

    monkeypatch.setattr(host.mcp, "call_tool", serve)
    host.mcp.sync_tools_into(host.registry)
    agent._effective_schemas()
    result = await program(runtime, """
        const mixed = await tools.mcp__fixture__frame({})
        const pic = mixed.content[1]
        inspect(mixed.content[0].text, pic.width, mixed.content[2].text, typeof pic.data, typeof mixed._renderedBlocks)
    """)
    assert not result.isError, result.content
    assert result.value["output"].strip() == "begin 1 end undefined undefined"
    assert not result.value["images"] and not result.additionalContexts
    assert PNG_SAMPLE not in str(session.events)
    assert len(list(host.attachments.root.glob("*/*.meta.json"))) == 1
    shown = await program(runtime, "inspect(pic)")
    assert len(calls) == 1 and len(shown.value["images"]) == 1
    ref = shown.value["images"][0].attachment
    assert host.attachments.to_data_url(ref.attachmentId).endswith(PNG_SAMPLE)


async def test_native_cua_returns_image_not_pixels(runtime, monkeypatch):
    host, _, agent = runtime
    monkeypatch.setenv("DSH_PTC_EXECUTION_MODE", "vm-script")

    class Capture(ToolDefinition):
        name = "cua"
        parameters = {"type": "object"}

        async def execute(self, args, exec_ctx):
            return {"data": PNG_SAMPLE, "type": "image", "mimeType": "image/png"}

        def render(self, args, value):
            return host.mcp._project_mcp_content([value], None, "screenshot")

    host.registry.register(Capture())
    agent._effective_schemas()
    result = await program(runtime, """
      const shot = await tools.cua({})
      inspect(shot instanceof Image,shot.width,typeof shot.data)
      inspect(shot)
      inspect("after")
    """)
    assert not result.isError, result.content
    assert "true 1 undefined" in result.value["output"]
    kinds = [b.type for b in result.content]
    assert kinds[0] == kinds[-1] == "text" and kinds.count("image") == 1
    assert PNG_SAMPLE not in str(result.content)


async def test_vm_cancellation_settles_nested_approval(runtime, monkeypatch, tmp_path):
    host, session, _ = runtime
    monkeypatch.setenv("DSH_PTC_EXECUTION_MODE", "vm-script")
    monkeypatch.setenv("DSH_PTC_SCRIPT_PERSISTENCE", "1")
    host.permissions.set_preset(session.id, "read-only")
    session.append("turn/start", TurnStartData(turn=1))
    stop = asyncio.Event()
    task = asyncio.create_task(program(runtime, """
      await tools.write({path:'stop.txt',content:'x',sandbox_permissions:'workspace-write',justification:'test'})
    """, stop))
    request = await pending(host, session)
    assert request["callId"] == "root:ptc:1"
    stop.set()
    result = await asyncio.wait_for(task, 9)
    assert result.isError and not (tmp_path / "stop.txt").exists()
    assert not host.ptc_workers and not host.permissions.list_pending(session.id)
    assert sum(e.type == "tool/ptc-dispatch" for e in session.events) == 1


async def test_vm_fails_closed_when_plan_active(runtime, monkeypatch):
    host, session, _ = runtime
    monkeypatch.setenv("DSH_PTC_EXECUTION_MODE", "vm-script")
    host.plan_manager.enter(session.id)
    result = await program(runtime, "inspect('disallowed')")
    assert result.error.info.code == "PERMISSION_DENIED"
    assert not host.ptc_workers


async def test_unmapped_image_is_deferred_once(runtime):
    host, _, agent = runtime

    class Photo(ToolDefinition):
        name = "unmapped"
        parameters = {"type": "object"}

        async def execute(self, args, exec_ctx):
            return {"summary": "one"}

        def render(self, args, value):
            return host.mcp._project_mcp_content(
                [{"type": "image", "data": PNG_SAMPLE, "mimeType": "image/png"}], None, self.name)

    host.registry.register(Photo())
    agent._effective_schemas()
    result = await program(runtime, "inspect((await tools.unmapped({})).summary)")
    assert result.value["output"] == "one\n"
    context, = result.additionalContexts
    assert context.source.kind == "ptc-mode" and context.content[0].type == "image"
    assert not result.value["images"] and PNG_SAMPLE not in str(context)


async def test_invalid_mcp_image_does_not_receive_a_placeholder(runtime):
    from dsh.contracts import HarnessError
    with pytest.raises(HarnessError):
        runtime[0].mcp._project_mcp_content(
            [{"type": "image", "data": "bad%%", "mimeType": "image/png"}], None, "fixture")
