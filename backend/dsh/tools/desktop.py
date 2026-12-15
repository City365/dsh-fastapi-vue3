"""Opt-in, observation-only Windows desktop tools. Handles never cross sessions."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import secrets
import sys

from dsh.contracts import HarnessError, ImageBlock, ToolDefinition
from dsh.tools.fsio import atomic_write_text


async def native(request):
    package = importlib.util.find_spec("windows_capture")
    if not package or not package.origin:
        raise HarnessError("Install the Windows desktop extra", "CUA_UNAVAILABLE")
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, "-I", "-X", "utf8", str(Path(__file__).with_name("windows_worker.py")),
        str(Path(package.origin).parents[1]), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP") if k in os.environ},
        creationflags=0x08000000,
    ))
    try:
        proc = await asyncio.shield(launch)
        out, _ = await asyncio.wait_for(proc.communicate(json.dumps(request).encode()), 12)
        response = json.loads(out)
        if "error" in response:
            raise HarnessError(response["error"], "CUA_CAPTURE_FAILED")
        return response["result"]
    except (TimeoutError, OSError, ValueError, KeyError) as exc:
        raise HarnessError("Windows capture unavailable", "CUA_UNAVAILABLE") from exc
    finally:
        if not launch.cancelled() and (not launch.done() or not launch.exception()):
            proc = await launch
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()


def require(condition):
    if not condition:
        raise HarnessError("Desktop access denied or expired", "CUA_DENIED")


class DesktopTool(ToolDefinition):
    name = "cua"
    description = ("Observe approved Windows apps only. listApps, getApp({selector: app id}), "
                   "listWindows({appHandle}), screenshot({appHandle,windowId}). Put arguments in params.")
    parameters = {"type": "object", "required": ["method"], "properties": {
        "method": {"type": "string", "enum": [
            "getCapabilities", "listApps", "findApps", "getApp", "listWindows", "screenshot"]},
        "params": {"type": "object"},
    }}

    def __init__(self, host, paths, driver=native):
        if driver is native and not importlib.util.find_spec("windows_capture"):
            raise ValueError("Install the Windows desktop extra")
        self.host = host
        self.driver = driver
        self.apps = {}
        for entry in paths:
            path = Path(entry.strip())
            if not path.is_absolute() or not path.is_file():
                raise ValueError("Absolute application path required")
            path = path.resolve()
            if path.suffix.lower() != ".exe" or path.stem.lower() in self.apps:
                raise ValueError("Expected unique EXE names")
            self.apps[path.stem.lower()] = str(path)
        self.file = host.home / "desktop-grants.json"
        self.grants = json.loads(self.file.read_text("utf8")) if self.file.exists() else {}
        if not isinstance(self.grants, dict) or any(
            not isinstance(g, dict) or not isinstance(g.get("path"), str)
            or "session" not in g or not (g["session"] is None or isinstance(g["session"], str))
            for g in self.grants.values()
        ):
            raise ValueError("Invalid desktop grants")
        self.handles = {}
        self.windows = {}
        self.running = {}

    def visible(self, sid):
        return [dict(id=k, **v) for k, v in self.grants.items()
                if v["session"] in (None, sid) and v["path"] in self.apps.values()]

    def save(self, grants):
        atomic_write_text(self.file, json.dumps(grants))
        self.grants = grants

    def revoke(self, sid, key):
        require(any(g["id"] == key for g in self.visible(sid)))
        self.save({k: v for k, v in self.grants.items() if k != key})
        for task in self.running.get(key, ()):
            task.cancel()
        for handle, (_, grant) in list(self.handles.items()):
            if grant == key:
                self.handles.pop(handle)
                self.windows.pop(handle, None)

    async def authorize(self, ctx, selector):
        require(isinstance(selector, str))
        path = self.apps.get(selector.lower()) or next(
            (p for p in self.apps.values() if os.path.normcase(p) == os.path.normcase(selector)), None)
        require(path and Path(path).resolve() == Path(path) and Path(path).is_file())
        sid = ctx.session_id
        key = next((g["id"] for g in self.visible(sid) if g["path"] == path), None)
        if not key:
            decision = await self.host.permissions.request_approval(
                sid, ctx.call_id, "cua.getApp", {"app": path},
                reason="允许读取该应用的窗口标题和截图，并将所选画面发送给模型。可在协作面板撤销。",
                session=ctx.session, signal=ctx.signal)
            require(decision.allowed and decision.scope in ("session", "profile") and not ctx.signal.is_set())
            key = secrets.token_hex(16)
            self.save({**self.grants, key: dict(path=path, session=sid if decision.scope == "session" else None)})
        running = await self.run_driver(ctx, key, dict(path=path, statusOnly=True))
        handle = next((h for h, pair in self.handles.items() if pair == (sid, key)), secrets.token_hex(16))
        self.handles[handle] = (sid, key)
        return {"appHandle": handle, "name": Path(path).stem, "running": running}

    async def run_driver(self, ctx, key, request):
        require(not ctx.signal.is_set())
        work = asyncio.create_task(self.driver(request))
        stop = asyncio.create_task(ctx.signal.wait())
        active = self.running.setdefault(key, set())
        active.add(work)
        try:
            await asyncio.wait([work, stop], return_when=asyncio.FIRST_COMPLETED)
            require(not ctx.signal.is_set() and (key is None or key in self.grants))
            result = work.result()
        finally:
            active.discard(work)
            if not active:
                self.running.pop(key, None)
            stop.cancel()
            if not work.done() and not work.cancelling():
                work.cancel()
            await asyncio.gather(work, stop, return_exceptions=True)

        require(not ctx.signal.is_set() and (key is None or key in self.grants))
        return result

    async def execute(self, args, ctx):
        sid = ctx.session_id
        require(ctx.session and sid and sid == ctx.session.id and not ctx.signal.is_set())
        require(not self.host._is_subagent_session(sid) and not self.host._is_employee_directory(ctx.session))
        message = next((e.data for e in reversed(ctx.session.events) if e.type == "user/message"), None)
        require(message and message.source.kind == "user")
        method, params = args["method"], args.get("params", {})
        if method == "getCapabilities":
            return dict(platform="windows", appLevelAccessibility=False, systemInput=False, keyboard=[],
                        sessionLocked=None, browser=False, coordinateSpace="screenshot-pixels",
                        permissions=dict(accessibility=False, screenRecording=bool(self.visible(sid))),
                        methods=self.parameters["properties"]["method"]["enum"])
        if method in ("listApps", "findApps"):
            query = params.get("query") or ""
            require(isinstance(query, str) and (not query or query.strip()))
            rows = []
            for path in self.apps.values():
                if query.lower() not in path.lower():
                    continue
                running = await self.run_driver(ctx, None, dict(path=path, statusOnly=True))
                if method == "listApps" and not running:
                    continue
                row = dict(id=path, identity=None, isRunning=running)
                row["name" if method == "listApps" else "displayName"] = Path(path).stem
                rows.append(row)
                if len(rows) > 20 and method == "findApps":
                    raise HarnessError("Narrow the application query", "AMBIGUOUS_APP")
            return rows
        if method == "getApp":
            return await self.authorize(ctx, params.get("selector"))

        handle = params.get("appHandle")
        owner, key = self.handles.get(handle, (None, None))
        require(owner == sid and key in self.grants)
        path = self.grants[key]["path"]
        require(Path(path).resolve() == Path(path) and Path(path).is_file())
        request = dict(path=path)
        if method == "screenshot":
            token = self.windows.get(handle, {}).get(params.get("windowId"))
            require(token)
            request["token"] = token
        else:
            require(method == "listWindows")

        result = await self.run_driver(ctx, key, request)
        if method == "listWindows":
            previous = {tuple(t): k for k, t in self.windows.get(handle, {}).items()}
            ids = {previous.get(tuple(row["token"])) or secrets.token_hex(16): row for row in result}
            self.windows[handle] = {k: row["token"] for k, row in ids.items()}
            return [dict(windowId=k, appName=Path(path).stem,
                         **{field: row[field] for field in ("title", "bounds", "isOnScreen", "onCurrentSpace")})
                    for k, row in ids.items()]
        require(self.windows.get(handle, {}).get(params.get("windowId")) == token)
        block = self.host.mcp._build_image_block(result.pop("data"), "image/png", "screenshot")
        return {**result, "windowId": params["windowId"], "coordinateSpace": "screenshot-pixels",
                "mimeType": "image/png", "pixelWidth": block.attachment.width, "pixelHeight": block.attachment.height,
                "attachment": block.attachment.model_dump(exclude_none=True)}

    def render(self, args, value):
        blocks = super().render(args, value)
        if isinstance(value, dict) and "attachment" in value:
            blocks.append(ImageBlock(attachment=value["attachment"]))
        return blocks
