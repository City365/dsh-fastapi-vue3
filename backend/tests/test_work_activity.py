"""Lifecycle, replay and ownership contracts for jobs, workflow and deliverables."""

import asyncio

import pytest

from dsh.contracts import HarnessError, ToolRunContext, TurnStartData
from dsh.contracts.events import TurnEndData
from dsh.jobs.activity import activity
from dsh.server.state import build_state


def context(session, name="workflow"):
    return ToolRunContext("tool-1", name, {}, session_id=session.id, cwd=session.header.cwd, session=session)


def script(body, *, background=False):
    return {"meta": {"name": "test", "description": "audit"}, "script": body,
            "args": {"inputs": [1, 2]}, "run_in_background": background}


@pytest.fixture
async def runtime(tmp_path):
    state = build_state(tmp_path / "home")
    try:
        yield state, state.create_session(provider="mock", cwd=str(tmp_path), agent_preset="standard")
    finally:
        await state.close_async()


async def test_job_wait_observation_cursor_and_ownership(runtime):
    host, session = runtime
    other = host.create_session(provider="mock")
    release = asyncio.Event()

    async def producer(emit):
        emit("first")
        await release.wait()
        emit("second")
        return 0

    sid = session.id
    job = host.jobs.submit(sid, "test", session.header.cwd, "workflow", producer)
    await asyncio.sleep(0)
    args = {"job_id": job.id}
    tool = host.registry.resolve("job_output")
    assert host.jobs.output(sid, job.id)["text"] == "first"
    assert (await tool.execute(args, context(session)))["text"] == "first"
    assert (await tool.execute({**args, "wait": True, "timeout_ms": 5}, context(session)))["status"] == "running"
    with pytest.raises(HarnessError):
        await tool.execute(args, context(other))
    release.set()
    snapshot = await tool.execute({**args, "wait": True}, context(session))
    assert snapshot["text"] == "second" and snapshot["status"] == "completed"
    assert (await tool.execute(args, context(session)))["lines"] == []
    assert host.jobs.output(sid, job.id)["lines"] == ["first", "second"]
    assert [e.type for e in session.events if e.type.startswith("job/")] == ["job/registered", "job/settled"]


async def test_kill_twice_before_start_is_single_settlement(runtime):
    host, session = runtime
    calls = []

    async def work(emit):
        calls.append(True)
        return 0

    job = host.jobs.submit(session.id, "never", "", "workflow", work)
    await host.jobs.stop(session.id, job.id)
    await host.jobs.stop(session.id, job.id)
    assert calls == [] and job.status == "stopped"
    assert [e.data["cause"] for e in session.events if e.type == "job/settled"] == ["kill"]


async def test_js_hooks_preserve_order_and_isolate_guest(runtime):
    host, session = runtime
    tool = host.registry.resolve("workflow")
    result = await tool.execute(script("""
        phase("test")
        log("hello")
        const p = await pipeline(args.inputs, x=>x+1, (v,x,i)=>v+x+i)
        const a = await parallel([()=>1, ()=>{throw Error('item')}, ()=>3])
        return [p, a, typeof process, typeof fetch, typeof require]
    """), context(session))
    assert result["result"] == [[3, 6], [1, None, 3], "undefined", "undefined", "undefined"]
    assert activity(host, session.id)["runs"][0]["status"] == "completed"


async def test_workflow_error_is_not_partial_success(runtime):
    host, session = runtime
    tool = host.registry.resolve("workflow")
    with pytest.raises(HarnessError):
        await tool.execute(script("throw new Error('bad')"), context(session))
    with pytest.raises(HarnessError):
        await tool.execute(script("return ???"), context(session))
    assert [r["status"] for r in activity(host, session.id)["runs"]] == ["error"]


async def test_child_interruption_cancels_workflow_before_job_settles(runtime, monkeypatch):
    host, session = runtime
    sid = session.id
    entered = asyncio.Event()

    async def hold(record, prompt):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(host.subagents, "_runner", hold)
    tool = host.registry.resolve("workflow")
    result = await tool.execute(script('phase("A"); return await agent("one")', background=True), context(session))
    await asyncio.wait_for(entered.wait(), 8)
    assert activity(host, sid)["runs"][0]["members"][0]["status"] == "running"
    await host.registry.resolve("job_kill").execute({"job_id": result["job_id"]}, context(session))
    run = activity(host, sid)["runs"][0]
    assert run["status"] == run["members"][0]["status"] == "cancelled"
    assert host.subagents.running_for_root(sid) == 0
    assert [e.type for e in session.events if e.type.startswith(("job/", "tool-workflow/"))] == [
        "job/registered", "tool-workflow/run-start", "tool-workflow/agent-start",
        "tool-workflow/agent-end", "tool-workflow/run-end", "job/settled",
    ]


async def test_cold_log_incomplete_intervals_never_lie_or_rerun(tmp_path):
    host = build_state(tmp_path)
    session = host.create_session(provider="mock")
    sid = session.id
    session.append("job/registered", dict(jobId="cold", owner=sid, label="job", startedAt=1, kind="workflow"))
    session.append("tool-workflow/run-start", dict(runId="run", name="A"))
    session.append("tool-workflow/agent-start", dict(runId="run", seq=1, label="one", childId="c"))
    await host.close_async()
    for _ in range(2):
        host = build_state(tmp_path)
        try:
            host.recover_scheduled_inboxes()
            row, = host.jobs.list(sid)
            assert row.status == "interrupted" and row.endedAt is None and row.historical
            run, = activity(host, sid)["runs"]
            assert run["status"] == run["members"][0]["status"] == "interrupted"
            assert not host._tasks and not host.subagents.list(sid)
            assert not any(e.type == "job/settled" for e in host.session(sid).events)
        finally:
            await host.close_async()


async def test_deliverables_atomic_current_file_only_and_restart(tmp_path):
    host = build_state(tmp_path / "home")
    workspace = tmp_path / "work"
    workspace.mkdir()
    session = host.create_session(provider="mock", cwd=str(workspace))
    sid = session.id
    tool = host.registry.resolve("present")
    target = workspace / "report.txt"
    target.write_text("one")
    outside = tmp_path / "outside.txt"
    outside.write_text("private")
    args = {"files": [{"path": target.name, "description": "report"}]}
    ctx = context(session, "present")
    try:
        with pytest.raises(HarnessError):
            await tool.execute(args, ctx)
        session.append("turn/start", TurnStartData(turn=1))
        for path in ("absent.txt", str(outside), "."):
            with pytest.raises(HarnessError):
                await tool.execute({"files": [*args["files"], {"path": path}]}, ctx)
        assert not any(e.type == "deliverables/presented" for e in session.events)
        await tool.execute(args, ctx)
        assert not activity(host, sid)["files"]
        session.append("turn/end", TurnEndData(turn=1, reason={"kind": "completed"}))
        assert activity(host, sid)["files"][0]["path"] == target.name
    finally:
        await host.close_async()
    host = build_state(tmp_path / "home")
    try:
        entry, = activity(host, sid)["files"]
        assert entry["name"] == target.name
        target.unlink()
        assert activity(host, sid)["files"][0]["path"] is None
    finally:
        await host.close_async()


async def test_settled_background_job_notifies_owner_once(runtime):
    host, session = runtime
    sid = session.id
    host.agent_for(sid)
    tool = host.registry.resolve("workflow")
    result = await tool.execute(script('log("once");return 42', background=True), context(session))
    await host.jobs.wait(sid, result["job_id"], timeout=10)
    await host.wait_idle(sid, timeout=10)
    notices = [e for e in session.events if e.type == "user/message" and e.data.source.kind == "tool-jobs"]
    assert len(notices) == 1 and "42" in notices[0].data.content[0].text
    assert sum(e.type == "turn/start" for e in session.events) == 1


async def test_parallel_members_do_not_each_wake_owner(runtime):
    host, session = runtime
    host.agent_for(session.id)
    result = await host.registry.resolve("workflow").execute(
        script('return await parallel([()=>agent("one"),()=>agent("two")])', background=True),
        context(session),
    )
    job = await host.jobs.wait(session.id, result["job_id"], timeout=10)
    await host.wait_idle(session.id, timeout=10)
    assert job.status == "completed"
    run, = activity(host, session.id)["runs"]
    assert [m["status"] for m in run["members"]] == ["completed", "completed"]
    assert [e.data.source.kind for e in session.events if e.type == "user/message"
            and e.data.source.kind in {"tool-jobs", "subagent-settled"}] == ["tool-jobs"]
    assert sum(e.type == "turn/start" for e in session.events) == 1
    assert not host.workflow_members


async def test_background_command_detached_from_calling_turn(runtime, monkeypatch):
    from dsh.tools.bash import BashTool

    host, session = runtime
    tool = BashTool()
    tool.jobs = host.jobs
    ctx = context(session, "bash")
    calls = []

    async def executor(**options):
        calls.append((options["command"], options["exec_ctx"].aborted))
        return {"exitCode": 0, "stdout": {"text": "done"}}

    monkeypatch.setattr(tool, "_executor", lambda: ["stub"])
    monkeypatch.setattr(tool, "_execute_windows", executor)
    monkeypatch.setattr(tool, "_execute_posix", executor)
    args = {"description": "audit", "command": "example", "run_in_background": True}
    result = await tool.execute(args, ctx)
    ctx.signal.set()
    job = await host.jobs.wait(session.id, result["job_id"], timeout=5)
    assert calls == [("example", False)]
    assert job.status == "completed"
    assert host.jobs.output(session.id, job.id)["text"] == "done"


async def test_rejected_producer_keeps_failure_after_restart(tmp_path):
    host = build_state(tmp_path)
    session = host.create_session(provider="mock")
    sid = session.id

    async def fail(emit):
        raise ValueError("member unavailable")

    try:
        job = host.jobs.submit(sid, "demo", "", "workflow", fail, context=context(session))
        await host.jobs.wait(sid, job.id, timeout=5)
        event, = [e for e in session.events if e.type == "job/settled"]
        assert event.data["producerReported"] is False
        assert event.data["cause"] == "producer"
    finally:
        await host.close_async()
    host = build_state(tmp_path)
    try:
        row, = host.jobs.list(sid)
        assert row.historical and row.status == "failed" and row.detail == "member unavailable"
        assert row.toolCall == {"callId": "tool-1", "rootCallId": "tool-1"}
        with pytest.raises(HarnessError, match="历史任务"):
            host.jobs.output(sid, row.id)
    finally:
        await host.close_async()
