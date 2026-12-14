"""Run DSH's pinned Node provider with a server-selected evaluation mode."""

import asyncio
import json
import os
import shutil
from pathlib import Path

from dsh.contracts import HarnessError
from dsh.contracts.messages import TextBlock

BRIDGE = Path(__file__).resolve().parents[3] / "frontend/scripts/ptc-runtime.mjs"


def mode():
    return os.environ.get("DSH_PTC_EXECUTION_MODE", "quickjs")


def persistent():
    return mode() == "persistent-in-memory" or (
        mode() == "vm-script" and os.environ.get("DSH_PTC_SCRIPT_PERSISTENCE") == "1"
    )


def instructions():
    form = "async function body" if mode() == "per-call" else "statements with top-level await, no top-level return"
    return (
        f"Run Node TypeScript ({mode()}, {form}). Declarations "
        f"{'persist in memory' if persistent() else 'do not persist'}. "
        "Use await import('node:path') for Node modules. Use await tools.name(args) for host tools. "
        "Only inspect(value) displays output. Image values expose path, width, height and attachmentId. "
        "A program approval applies once. Nested tools retain separate approvals. Never replay effects."
    )


async def execute_node(run, args, policy):
    node = shutil.which("node")
    if not node or not BRIDGE.is_file() or mode() not in {"persistent-in-memory", "per-call", "vm-script"}:
        raise HarnessError("Node PTC provider unavailable or invalid mode", "CODE_RUN_UNAVAILABLE")
    if policy.directory_access or run.host.plan_manager.get_state(run.ctx.session_id).get("active"):
        raise HarnessError("Node cannot enforce this directory or plan policy", "PERMISSION_DENIED")
    spec = {
        "mode": mode(), "persist": mode() == "vm-script" and persistent(),
        "program": args["code"], "names": list(run.bound), "cwd": run.ctx.cwd,
        "timeoutMs": args.get("timeoutMs", 120000),
        "policy": {"mode": policy.mode, "workspaceRoot": policy.workspace_root,
                   "additionalWritableRoots": list(policy.additional_writable_roots)},
    }
    async with run.entry.environment((node, str(BRIDGE)), run.ctx, run.bound) as proc:
        return await exchange(run, proc, spec)


async def exchange(run, proc, spec):
    async def send(data):
        proc.stdin.write((json.dumps(data, allow_nan=False) + "\n").encode())
        await proc.stdin.drain()

    await send(spec)
    reader = asyncio.create_task(proc.stdout.readline())
    try:
        while True:
            await asyncio.wait([reader, *run.running.values()], return_when=asyncio.FIRST_COMPLETED)
            if reader.done():
                raw = reader.result()
                if not raw:
                    raise ValueError("Node provider exited. Check Node and the pinned DSH dependencies.")
                packet = json.loads(raw)
                if "failure" in packet:
                    raise ValueError(packet["failure"])
                if "result" in packet:
                    return project(run, packet["result"])
                run.enqueue(packet["call"])
                reader = asyncio.create_task(proc.stdout.readline())
            for seq, task in list(run.running.items()):
                if task.done():
                    del run.running[seq]
                    run.exclusive = False
                    await send({"id": seq, **task.result()})
            run.admit()
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


def project(run, result):
    blocks = []
    run.clipped = bool(result.get("outputTruncated"))
    for item in result["output"]:
        if item["type"] == "image":
            blocks.append(run.select_image(item["attachment"]["attachmentId"]))
        else:
            run.output += item["text"]
            blocks.append(TextBlock(text=item["text"]))
    if result.get("error"):
        raise ValueError(result["error"].get("message") or str(result["error"]))
    if run.clipped:
        notice = "\n[Output truncated. Check effects before retrying.]"
        run.output += notice
        blocks.append(TextBlock(text=notice))
    return {"output": run.output, "images": run.images, "blocks": blocks,
            "outputTruncated": run.clipped, "sandbox": result.get("sandbox")}
