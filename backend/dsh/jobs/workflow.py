"""Session-owned orchestration. A disposable QuickJS process handles pure JS only."""

import asyncio
import importlib.util
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from dsh.contracts import HarnessError, ToolDefinition, ToolRunContext
from dsh.tools.schema import validate_json_schema


class WorkflowTool(ToolDefinition):
    name = "workflow"
    description = (
        "Only for explicit workflow requests or large multi-agent tasks. Supply meta {name,description} "
        "and a JavaScript async function body returning a JSON value. No OS, files, timers or network. "
        "Use await agent(prompt, {label,phase,schema,provider,model}), await parallel([()=>agent(...)]), "
        "await pipeline(items,...stages) where stages take (prev,item,index), phase(title), log(text), args. "
        "Use run_in_background for a job id. Never repeat a workflow automatically after interruption."
    )
    parameters = {"type": "object", "properties": {
        "script": {"type": "string"}, "args": {"type": "object"}, "run_in_background": {"type": "boolean"},
        "meta": {"type": "object", "required": ["name", "description"], "properties": {
            "name": {"type": "string"}, "description": {"type": "string"},
            "phases": {"type": "array"}, "whenToUse": {"type": "string"},
        }},
    }, "required": ["meta", "script"]}

    def __init__(self, host):
        self.host = host
        self.active: set[str] = set()

    async def execute(self, args: Any, exec_ctx: ToolRunContext):
        name = args["meta"]["name"].strip()
        if not name or not args["script"].strip() or not args["meta"]["description"].strip():
            raise HarnessError("Workflow needs a name, description and script", "INVALID_ARGS")
        if exec_ctx.aborted:
            raise asyncio.CancelledError
        if args.get("run_in_background"):
            return await self.start_batch(args, exec_ctx, notify=True)
        task = asyncio.create_task(self._run(exec_ctx.session_id, args, lambda _: None))
        cancel = asyncio.create_task(exec_ctx.signal.wait())
        try:
            await asyncio.wait([task, cancel], return_when=asyncio.FIRST_COMPLETED)
            if exec_ctx.aborted:
                raise asyncio.CancelledError
            return {"result": await task}
        finally:
            task.cancel()
            cancel.cancel()
            await asyncio.gather(task, cancel, return_exceptions=True)

    async def start_batch(self, args, ctx, *, notify=False):
        async def produce(emit):
            value = await self._run(ctx.session_id, args, emit)
            emit(json.dumps(value, ensure_ascii=False))
            return 0

        job = self.host.jobs.submit(ctx.session_id, args["meta"]["name"], ctx.cwd, "workflow", produce,
                                    notify=notify, context=ctx if notify else None)
        return {"job_id": job.id, "status": job.status}

    async def _run(self, sid, args, emit):
        spec = importlib.util.find_spec("quickjs")
        if not spec or not spec.origin:
            raise HarnessError("Install quickjs-ng to use workflow", "WORKFLOW_UNAVAILABLE")
        session = self.host.session(sid)
        run_id = uuid.uuid4().hex
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-I", "-X", "utf8", str(Path(__file__).with_name("guest.py")),
            str(Path(spec.origin).parents[1]), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=2**20,
            env={k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP") if k in os.environ},
        ))
        try:
            proc = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            proc = await spawn
            proc.kill()
            await proc.wait()
            raise
        running = {}
        slots = asyncio.Semaphore(max(1, min(8, self.host.subagents.max_parallel or 8)))
        opened = False
        reason = "error"

        def record(kind, **data):
            session.append("tool-workflow/" + kind, {"runId": run_id, **data}, ignorable=True)

        async def exchange(payload):
            text = payload if isinstance(payload, str) else json.dumps(payload, allow_nan=False)
            proc.stdin.write((text + "\n").encode())
            await proc.stdin.drain()
            raw = await asyncio.wait_for(proc.stdout.readline(), 5)
            if not raw:
                raise ValueError("Workflow worker stopped")
            packet = json.loads(raw)
            if "error" in packet:
                raise ValueError(packet["error"])
            return packet

        async def member(item):
            async with slots:
                return await self._member(session, item, record, emit)

        try:
            await exchange({"script": args["script"], "args": args.get("args", {})})
            self.active.add(run_id)
            record("run-start", name=args["meta"]["name"])
            opened = True
            payload = "start"
            while True:
                packet = await exchange(payload)
                terminal = packet.get("terminal")
                if terminal and "error" in terminal:
                    raise ValueError(terminal["error"])
                for event in packet["events"]:
                    if "line" in event:
                        emit(event["line"])
                    else:
                        seq = event["seq"]
                        if seq in running or not isinstance(seq, int) or not 1 <= seq <= 128:
                            raise ValueError("Invalid member sequence")
                        running[seq] = asyncio.create_task(member(event))
                if terminal is not None:
                    if "value" not in terminal:
                        raise ValueError("Expected serializable workflow result")
                    reason = "completed"
                    return terminal["value"]
                if not running:
                    raise ValueError("Unresolved promise without pending members")
                await asyncio.wait(running.values(), return_when=asyncio.FIRST_COMPLETED)
                seq = next(k for k, t in running.items() if t.done())
                payload = {"seq": seq, "value": running.pop(seq).result()}
        except asyncio.CancelledError:
            reason = "cancelled"
            raise
        except (ValueError, TimeoutError, OSError) as exc:
            raise HarnessError(str(exc) or "Workflow worker timeout", "WORKFLOW_FAILED") from exc
        finally:
            for task in running.values():
                task.cancel()
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await asyncio.gather(proc.communicate(), *running.values(), return_exceptions=True)
            self.active.discard(run_id)
            if opened:
                record("run-end", stopReason=reason)

    async def _member(self, session, item, record, emit):
        opts = item["options"]
        seq = item["seq"]
        label = opts.get("label") or f"member-{seq}"
        schema = opts.get("schema")
        prompt = item["prompt"]
        if schema is not None:
            if not isinstance(schema, dict) or schema.get("type") != "object":
                raise ValueError("Member schema must describe an object")
            prompt += "\nReturn only JSON matching " + json.dumps(schema)
        tool = self.host.registry.resolve("invoke_subagent")
        call = {"prompt": prompt, "role": label, **{k: opts[k] for k in ("provider", "model") if k in opts}}
        ctx = ToolRunContext(uuid.uuid4().hex, tool.name, call, session_id=session.id, cwd=session.header.cwd)
        denial = await self.host._enforce_tool_policy(tool, call, ctx)
        if denial:
            raise ValueError(denial)
        child = (await tool.execute(call, ctx))["subagent"]["sessionId"]
        self.host.workflow_members.add(child)
        outcome = "failed"
        try:
            phase = {"phase": opts["phase"]} if opts.get("phase") else {}
            record("agent-start", seq=seq, label=label, childId=child, **phase)
            emit(f"{label} started")
            result = await self.host.subagents.wait_agent(session.id, child)
            if result.status != "completed":
                outcome = "cancelled" if result.status == "stopped" else "failed"
                return None
            value = result.result
            if schema:
                try:
                    value = json.loads(value)
                except (ValueError, TypeError):
                    return None
                if validate_json_schema(schema, value):
                    return None
            outcome = "completed"
            return value
        except asyncio.CancelledError:
            outcome = "cancelled"
            await self.host.subagents.stop_agent(session.id, child)
            raise
        finally:
            self.host.workflow_members.discard(child)
            record("agent-end", seq=seq, outcome=outcome)
            emit(f"{label} {outcome}")
