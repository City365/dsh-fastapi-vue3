"""Scoped programmatic tool calling. Only run_code is a direct model tool."""

import asyncio
import importlib.util
import json
import os
import shutil
import sys
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from pydantic_core import to_jsonable_python

from dsh.contracts import HarnessError, TextBlock, ToolDefinition
from dsh.sandbox.escalation import escalation_schema_fields, resolve_tool_sandbox_policy
from dsh.tools import ptc_node
from dsh.tools.ptc_images import program_value, stored_block
from dsh.tools.pipeline import ToolPipeline, aborted_result, failure_result
from dsh.tools.registry import ToolRegistry


def signature(schema):
    if not isinstance(schema, dict):
        return "unknown"
    if "enum" in schema and isinstance(schema["enum"], list):
        return "|".join(json.dumps(v, ensure_ascii=False) for v in schema["enum"])
    kind = schema.get("type")
    if kind == "array":
        return f"Array<{signature(schema.get('items') or {})}>"
    if kind == "object" and schema.get("properties"):
        fields = []
        for key, prop in schema["properties"].items():
            required = key in schema.get("required", []) or (isinstance(prop, dict) and prop.get("required") is True)
            fields.append(json.dumps(key) + (":" if required else "?:") + signature(prop))
        return "{" + ",".join(fields) + "}"
    if not isinstance(kind, str):
        return "unknown"
    return {"string": "string", "integer": "number", "number": "number",
            "boolean": "boolean", "object": "object"}.get(kind, "unknown")


class ProgramRegistry(ToolRegistry):
    def __init__(self, host, session):
        super().__init__()
        self.entry = RunCode(host, session)
        self.register(self.entry)
        self.entry.bind()

    def prompt_sdk(self):
        return self.entry.sdk

    def schemas(self):
        self.entry.bind()
        return super().schemas()


@asynccontextmanager
async def worker(*args):
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=8 * 1024 * 1024,
        env={k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP") if k in os.environ},
    ))
    try:
        yield await asyncio.shield(spawn)
    finally:
        proc = await spawn
        if proc.returncode is None:
            try:
                if args[-1] == str(ptc_node.BRIDGE):
                    proc.stdin.close()
                    try:
                        await asyncio.wait_for(proc.wait(), 4)
                    except TimeoutError:
                        proc.kill()
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
        if proc.returncode is None:
            await proc.communicate()


# Only parse stdin with Node. Program code executes exclusively inside QuickJS.
STRIP = r"""
const { stripTypeScriptTypes } = require('node:module')
try {
  const code = require('node:fs').readFileSync(0,'utf8')
  const prefix = 'async function main(){\n'
  process.stdout.write(JSON.stringify({program:stripTypeScriptTypes(prefix+code+'\n}').slice(prefix.length,-2)}))
} catch(e) {process.stdout.write(JSON.stringify({error:String(e)}))}
"""


async def strip_types(source):
    node = shutil.which("node")
    if not node:
        raise HarnessError("PTC requires Node with stripTypeScriptTypes", "CODE_RUN_UNAVAILABLE")
    async with worker(node, "--no-warnings", "-e", STRIP) as proc:
        raw, _ = await proc.communicate(source.encode())
        data = json.loads(raw)
        if "error" in data:
            raise ValueError(data["error"])
        return data["program"]


class RunCode(ToolDefinition):
    name = "run_code"
    timeout_ms = 605000
    description = (
        "Run an isolated TypeScript async function body. Use await tools.name(args) and inspect(value) "
        "to show selected results. Declarations persist in memory until reset, error, restart, scope change or cancellation. Avoid top-level return. No direct filesystem, imports or Node globals. "
        "Nested tools require their own approvals. Never automatically repeat effects after an error."
    )
    parameters = {"type": "object", "required": ["code", "description"], "additionalProperties": False,
                  "properties": {"code": {"type": "string"}, "description": {"type": "string"},
                                 "timeoutMs": {"type": "integer", "minimum": 1, "maximum": 600000},
                                 **escalation_schema_fields("program")}}

    def __init__(self, host, session):
        if ptc_node.mode() != "quickjs":
            self.description = ptc_node.instructions()
        self.host = host
        self.session = session
        self.tools = host.plugins.plane("ptc").registry
        self.scoped_pipeline = ToolPipeline(self.tools, cwd=session.header.cwd or host.settings.cwd,
                                            policy_gate=host._enforce_tool_policy, spill_store=host.spill)
        self.lock = asyncio.Lock()
        self.resources = AsyncExitStack()
        self.images = {}
        self.proc = None
        self.scope = None

    async def release(self):
        self.images.clear()
        self.proc = self.scope = None
        self.host.ptc_workers.discard(self)
        await self.resources.aclose()

    @asynccontextmanager
    async def environment(self, argv, ctx, bound):
        if ctx.arguments.get("sandbox_permissions") or (ptc_node.mode() != "quickjs" and not ptc_node.persistent()):
            async with worker(*argv) as temporary:
                yield temporary
            return
        mode = ctx.session.last_event_of("sandbox/mode")
        scope = (argv, ptc_node.mode(), ctx.sandbox_policy.additional_writable_roots, ctx.cwd, ctx.sandbox_policy.mode, mode.seq if mode else None,
                 tuple((name, id(tool)) for name, tool in bound.items()))
        if self.proc and (self.scope != scope or self.proc.returncode is not None):
            await self.release()
        if not self.proc:
            self.proc = await self.resources.enter_async_context(worker(*argv))
            self.scope = scope
            self.host.ptc_workers.add(self)
        try:
            yield self.proc
        except BaseException:
            await self.release()
            raise

    def bind(self):
        tools = self.host._filter_session_tools(self.session, self.tools.list())
        self.bound = {t.name: t for t in tools if t.name != self.name}
        declarations = []
        for name, tool in sorted(self.bound.items()):
            result = "{lines:{number:number,text:string}[],totalLines:number}" if name == "read" else "any"
            declarations.append(f"{json.dumps(name)}(args:{signature(tool.parameters or {})}):Promise<{result}>")
        self.sdk = "declare const tools: {\n" + ";\n".join(declarations) + "\n}"

    def render(self, args, value):
        if not value["images"]:
            return super().render(args, value["output"] or "(no output)")
        return value["blocks"]

    def presentation_meta(self, args, value):
        return {"outputTruncated": value["outputTruncated"], "runtime": ptc_node.mode(),
                "sandbox": value.get("sandbox")}

    async def execute(self, args, exec_ctx):
        if not all(isinstance(args.get(k), str) and args[k].strip() for k in ("description", "code")):
            raise HarnessError("description and code must be nonempty", "INVALID_ARGS")
        if not exec_ctx.session or exec_ctx.session is not self.session or not exec_ctx.sandbox_policy:
            raise HarnessError("Missing program session or sandbox policy", "TOOL_CONTEXT_UNAVAILABLE")
        budget = args.get("timeoutMs", 120000)
        if type(budget) is not int or not 1 <= budget <= 600000:
            raise HarnessError("Invalid timeoutMs", "INVALID_ARGS")
        run = Program(self, exec_ctx, self.bound, budget)
        changed = asyncio.Event()

        def invalidate(event):
            if (event.get("type") == "permission/preset_changed"
                    and event.get("sessionId") == exec_ctx.session_id
                    and event.get("preset") != exec_ctx.sandbox_policy.mode):
                changed.set()

        dispose = self.host.permissions.subscribe(invalidate)
        task = asyncio.create_task(run.execute(args))
        abort = asyncio.create_task(exec_ctx.signal.wait())
        change = asyncio.create_task(changed.wait())
        try:
            await asyncio.wait([task, abort, change], timeout=budget / 1000, return_when=asyncio.FIRST_COMPLETED)
            if exec_ctx.aborted:
                raise asyncio.CancelledError
            if changed.is_set():
                raise ValueError("Sandbox mode changed during execution")
            if not task.done():
                raise ValueError("Program timed out")
            return task.result()
        except (OSError, ValueError, RuntimeError) as exc:
            hint = " [Output truncated. Check existing effects.]" if run.clipped else ""
            raise HarnessError(run.output + str(exc)[:1500] + hint, "CODE_RUN_FAILED") from exc
        finally:
            dispose()
            for t in (task, abort, change):
                if not t.done():
                    t.cancel()
            await asyncio.gather(task, abort, change, return_exceptions=True)


class Program:
    def __init__(self, entry, ctx, bound, budget):
        self.entry, self.host, self.ctx, self.bound = entry, entry.host, ctx, bound
        self.limit = budget * 1024 // 60000
        self.clipped = False
        self.count = 0
        self.output = ""
        self.cache = {} if ctx.arguments.get("sandbox_permissions") else entry.images
        self.images = []
        self.image_bytes = 0
        self.queue = deque()
        self.running = {}
        self.exclusive = False

    async def dispatch(self, call):
        ctx = self.ctx
        name, args = call["name"], call["args"]
        sub = f"{ctx.call_id}:ptc:{call['id']}"
        ids = dict(rootCallId=ctx.call_id, parentCallId=ctx.call_id, subCallId=sub, name=name, arguments=args)
        ctx.session.append("tool/ptc-dispatch-start", ids, ignorable=True)
        result = aborted_result()
        try:
            if self.entry.tools.resolve(name) is not self.bound[name]:
                raise ValueError("UNKNOWN_TOOL: " + name)
            pipeline = self.host.pipeline if self.host.registry.resolve(name) else self.entry.scoped_pipeline
            result = await pipeline.execute(
                name=name, arguments=json.dumps(args, allow_nan=False), call_id=sub,
                root_call_id=ctx.call_id, session_id=ctx.session_id, signal=ctx.signal, cwd=ctx.cwd,
            )
            if not result.isError:
                try:
                    result.content = [stored_block(self.host.attachments, block) for block in result.content]
                except (OSError, ValueError, HarnessError) as exc:
                    result = failure_result(str(exc), code="IMAGE_UNAVAILABLE")
        finally:
            record = dict(ids, isError=result.isError, content=to_jsonable_python(result.content, exclude_none=True))
            if result.meta is not None:
                record["meta"] = to_jsonable_python(result.meta)
            if result.isError:
                info = result.error.info
                record["error"] = dict(name=info.name if info else "Error", code=info.code if info else "TOOL_FAILED",
                                       reason=result.error.message)
            ctx.session.append("tool/ptc-dispatch", record, ignorable=True)
        if result.isError:
            return {"error": dict(toolName=name, code=record["error"]["code"], name="ToolCallError", message=result.error.message)}
        for message in result.additionalContexts or []:
            ctx.defer_context(message)
        if result.concludesTurn:
            ctx.conclude_turn()
        return program_value(self, name, result)

    def admit(self):
        while self.queue and not self.exclusive and len(self.running) < 10:
            call = self.queue[0]
            name = call["name"]
            tool = self.bound.get(name)
            if (tool is None or self.entry.tools.resolve(name) is not tool
                    or not self.host._filter_session_tools(self.ctx.session, [tool])):
                raise ValueError("UNKNOWN_TOOL: " + name)
            try:
                safe = tool.is_concurrency_safe(call["args"])
            except Exception:
                safe = False
            if not safe and self.running:
                return
            self.exclusive = not safe
            self.queue.popleft()
            self.running[call["id"]] = asyncio.create_task(self.dispatch(call))

    async def execute(self, args):
        async with self.entry.lock:
            return await self.run_locked(args)

    async def run_locked(self, args):
        policy = await resolve_tool_sandbox_policy("run_code", args, self.ctx, subject="program")
        if ptc_node.mode() != "quickjs":
            try:
                return await ptc_node.execute_node(self, args, policy)
            finally:
                await self.drain()
        return await self.quickjs(args)

    async def drain(self):
        for task in self.running.values():
            task.cancel()
        await asyncio.gather(*self.running.values(), return_exceptions=True)

    async def quickjs(self, args):
        spec = importlib.util.find_spec("quickjs")
        if not spec or not spec.origin:
            raise HarnessError("Install quickjs-ng for PTC", "CODE_RUN_UNAVAILABLE")
        source = await strip_types(args["code"])
        try:
            argv = (sys.executable, "-I", "-X", "utf8", str(Path(__file__).with_name("ptc_guest.py")),
                    str(Path(spec.origin).parents[1]))
            async with self.entry.environment(argv, self.ctx, self.bound) as proc:
                return await self.exchange(proc, {"program": source, "names": list(self.bound)})
        finally:
            await self.drain()

    def select_image(self, key):
        if key not in self.cache:
            raise ValueError("Image no longer available")
        block = self.cache[key]
        self.image_bytes += block.attachment.bytes
        if self.image_bytes > 64 * 1024 * 1024 or len(self.images) >= 128:
            raise ValueError("Image output limit exceeded")
        self.images.append(block)
        return block

    def enqueue(self, call):
        self.count += 1
        if self.count > self.limit or len(self.queue) + len(self.running) >= 128:
            raise ValueError("Program tool call limit exceeded")
        if call["id"] != self.count or not isinstance(call["name"], str):
            raise ValueError("Invalid program binding")
        self.queue.append(call)

    async def exchange(self, proc, payload):
        blocks = []
        while True:
            proc.stdin.write((json.dumps(payload, allow_nan=False) + "\n").encode())
            await proc.stdin.drain()
            raw = await proc.stdout.readline()
            if not raw:
                raise ValueError("Program worker stopped")
            packet = json.loads(raw)
            for part in packet.get("parts", []):
                self.output += part["text"]
                blocks.append(TextBlock(text=part["text"]))
                blocks.extend(self.select_image(key) for key in part["images"])
            self.clipped |= bool(packet.get("clipped"))
            if "failure" in packet:
                raise ValueError(packet["failure"] or "Program failed")
            if packet["done"]:
                if packet["clipped"]:
                    notice = "\n[Output truncated. Check effects before retrying.]"
                    self.output += notice
                    blocks.append(TextBlock(text=notice))
                return {"output": self.output, "images": self.images, "blocks": blocks,
                        "outputTruncated": packet["clipped"]}
            for call in packet["calls"]:
                self.enqueue(call)
            self.admit()
            if not self.running:
                raise ValueError("Unresolved promise without pending tools")
            await asyncio.wait(self.running.values(), return_when=asyncio.FIRST_COMPLETED)
            seq = next(i for i, task in self.running.items() if task.done())
            payload = {"id": seq, **self.running.pop(seq).result()}
            self.exclusive = False
