"""Opt-in, window-scoped Windows desktop tools. Handles never cross sessions."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import secrets
import sys
import time

from dsh.contracts import HarnessError, ImageBlock, ToolDefinition
from dsh.tools.desktop_actions import ACTIONS, SYSTEM_ONLY, prepare, tree_options
from dsh.tools.fsio import atomic_write_text


async def native(request):
    package = importlib.util.find_spec("windows_capture")
    if not package or not package.origin:
        raise HarnessError("Install the Windows desktop extra", "CUA_UNAVAILABLE")
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, "-I", "-X", "utf8", str(Path(__file__).with_name("windows_worker.py")),
        str(Path(package.origin).parents[1]), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={k: os.environ[k] for k in ("SystemRoot", "SystemDrive", "ProgramData", "TEMP", "TMP") if k in os.environ},
        creationflags=0x08000000,
    ))
    system = request.get("system", False)
    try:
        proc = await asyncio.shield(launch)
        payload = json.dumps(request).encode()
        if system:
            # The open pipe is the input lease. EOF cancels the worker, including on host exit.
            proc.stdin.write(payload + b"\n")
            await proc.stdin.drain()
            out = await asyncio.wait_for(proc.stdout.read(), 18)
        else:
            out, _ = await asyncio.wait_for(proc.communicate(payload), 12)
        response = json.loads(out)
        if "error" in response:
            raise HarnessError(response["error"], "CUA_ACTION_FAILED" if "method" in request else "CUA_CAPTURE_FAILED")
        return response["result"]
    except (TimeoutError, OSError, ValueError, KeyError) as exc:
        raise HarnessError("Windows capture unavailable", "CUA_UNAVAILABLE") from exc
    finally:
        if not launch.cancelled() and (not launch.done() or not launch.exception()):
            proc = await launch
            if system:
                proc.stdin.close()
                # Never terminate a worker between mouse-down and its finally block.
                await asyncio.shield(proc.wait())
            elif proc.returncode is None:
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
    description = ("Use {method,params}. listApps/findApps, getApp({selector}), listWindows({appHandle}). "
                   "Approved control apps auto-start on selection. For getState and screenshot pass appHandle,windowId. "
                   "Observe before each action. invoke/setValue require both handles, snapshotId, elementId. "
                   "typeText/pressKey need foreground focused Edit. click/mouseMove/scroll require foreground screenshot. "
                   "Explicit useSystemInput:true for approved foreground system input, modifiers on pressKey/click; "
                   "drag(fromX,fromY,toX,toY), paste(text). Observe again after each action. Never replay uncertain input.")
    parameters = {"type": "object", "required": ["method"], "properties": {
        "method": {"type": "string", "enum": [
            "getCapabilities", "listApps", "findApps", "getApp", "listWindows", "screenshot", "getState", "launchApp", "activate", *ACTIONS]},
        "params": {"type": "object"},
    }}

    def __init__(self, host, paths, driver=native, controls=(), system_apps=()):
        if driver is native and not all(importlib.util.find_spec(m) for m in ("windows_capture", "clr")):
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
        self.controls = {str(Path(p).resolve()) for p in controls if p and Path(p).is_absolute()}
        if not self.controls.issubset(self.apps.values()):
            raise ValueError("Control apps must be explicitly listed in DSH_WINDOWS_APPS")
        self.system_apps = {str(Path(p).resolve()) for p in system_apps if p and Path(p).is_absolute()}
        if not self.system_apps.issubset(self.controls):
            raise ValueError("System input requires an explicitly configured control app")
        self.system_active = False
        self.identities = {p: self.stamp(p) for p in self.controls}
        self.observed = {}
        self.starting = set()
        self.unconfirmed = set()
        self.busy = set()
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

    @staticmethod
    def stamp(path):
        stat = Path(path).stat()
        return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]

    def control(self, key):
        grant = self.grants.get(key, {})
        path = grant.get("path")
        return (path in self.controls and grant.get("control") is True
                and grant.get("stamp") == self.identities[path] == self.stamp(path))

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
                self.observed.pop(handle, None)

    async def authorize(self, ctx, selector):
        require(isinstance(selector, str) and selector.strip())
        path = self.apps.get(selector.lower()) or next(
            (p for p in self.apps.values() if os.path.normcase(p) == os.path.normcase(selector)), None)
        if not path:
            matches = [p for p in self.apps.values()
                       if selector in await self.run_driver(ctx, None, dict(path=p, discover=True))]
            require(len(matches) == 1)
            path = matches[0]
        require(path and Path(path).resolve() == Path(path) and Path(path).is_file())
        sid = ctx.session_id
        control = path in self.controls
        system = path in self.system_apps
        require(not control or self.stamp(path) == self.identities[path])
        key = next((g["id"] for g in self.visible(sid) if g["path"] == path
                    and g.get("system", False) is system and g.get("control") is control and (not control or self.control(g["id"]))), None)
        if not key:
            decision = await self.host.permissions.request_approval(
                sid, ctx.call_id, "cua.getApp", {"app": path},
                reason=(("允许全局键鼠输入、组合键、拖拽及临时替换剪贴板粘贴。" if system else "")
                        + ("允许启动及激活应用、操作界面元素、点击、滚动和输入文字。" if control else "仅允许观察。")
                        + "可将窗口标题、辅助功能树和截图发送给模型。可在协作面板撤销。"),
                session=ctx.session, signal=ctx.signal)
            require(decision.allowed and decision.scope in ("session", "profile") and not ctx.signal.is_set())
            key = secrets.token_hex(16)
            self.save({**self.grants, key: dict(path=path, control=control, system=system, stamp=self.identities.get(path),
                                              session=sid if decision.scope == "session" else None)})
        running = await self.run_driver(ctx, key, dict(path=path, statusOnly=True))
        if running:
            self.unconfirmed.discard(path)
        if control and not running:
            running = await self.launch(ctx, key, path)
        handle = next((h for h, pair in self.handles.items() if pair == (sid, key)), secrets.token_hex(16))
        self.handles[handle] = (sid, key)
        return {"appHandle": handle, "name": Path(path).stem, "running": running}

    async def launch(self, ctx, key, path):
        if path in self.unconfirmed:
            raise HarnessError("Prior launch uncertain. Check listApps before retrying.", "CUA_LAUNCH_UNKNOWN")
        require(self.control(key) and path not in self.starting)
        self.unconfirmed.add(path)
        self.starting.add(path)
        try:
            await self.run_driver(ctx, key, dict(path=path, launch=True, stamp=self.identities[path]))
            for _ in range(15):
                if await self.run_driver(ctx, key, dict(path=path, statusOnly=True)):
                    self.unconfirmed.discard(path)
                    return True
                await asyncio.sleep(.15)
            raise HarnessError("Launch unconfirmed. Check listApps before retrying.", "CUA_LAUNCH_UNKNOWN")
        finally:
            self.starting.remove(path)

    async def run_driver(self, ctx, key, request):
        require(not ctx.signal.is_set() and (key is None or key in self.grants))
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
            methods = self.parameters["properties"]["method"]["enum"]
            if not self.controls:
                methods = [m for m in methods if m not in (*ACTIONS, "activate", "launchApp")]
            if not self.system_apps:
                methods = [m for m in methods if m not in SYSTEM_ONLY]
            return dict(platform="windows", appLevelAccessibility=False, systemInput=bool(self.system_apps),
                        keyboard=["window"] if self.controls else [],
                        sessionLocked=None, browser=False, coordinateSpace="screenshot-pixels",
                        permissions=dict(accessibility=bool(self.visible(sid)), screenRecording=bool(self.visible(sid))),
                        methods=methods)
        if method in ("listApps", "findApps"):
            query = params.get("query") or ""
            require(isinstance(query, str) and (not query or query.strip()))
            rows = []
            for path in self.apps.values():
                ids = await self.run_driver(ctx, None, dict(path=path, discover=True))
                if query.lower() not in path.lower() and query not in ids:
                    continue
                running = bool(ids)
                if method == "listApps" and not running:
                    continue
                row = dict(id=path, identity=None, isRunning=running, appUserModelIds=sorted(set(filter(None, ids))))
                row["name" if method == "listApps" else "displayName"] = Path(path).stem
                rows.append(row)
                if len(rows) > 20 and method == "findApps":
                    raise HarnessError("Narrow the application query", "AMBIGUOUS_APP")
            return rows
        if method == "getApp":
            return await self.authorize(ctx, params.get("selector"))

        handle = params.get("appHandle")
        require(isinstance(handle, str))
        owner, key = self.handles.get(handle, (None, None))
        require(owner == sid and key in self.grants)
        path = self.grants[key]["path"]
        require(Path(path).resolve() == Path(path) and Path(path).is_file())
        if method == "launchApp":
            require(self.control(key))
            if await self.run_driver(ctx, key, dict(path=path, statusOnly=True)):
                self.unconfirmed.discard(path)
                return dict(dispatched=False)
            return dict(dispatched=await self.launch(ctx, key, path))
        require(handle not in self.busy)
        self.busy.add(handle)
        try:
            return await self.window_request(ctx, method, params, handle, path, key)
        finally:
            self.busy.remove(handle)

    async def window_request(self, ctx, method, params, handle, path, key):
        request = dict(path=path)
        window = params.get("windowId")
        if method in ("getState", "screenshot", "activate", *ACTIONS):
            require(isinstance(window, str))
            token = self.windows.get(handle, {}).get(window)
            require(token)
            request["token"] = token
            previous = self.observed.pop(handle, None)
            if method == "getState":
                request.update(method=method, options=tree_options(params))
            elif method == "activate":
                require(self.control(key) and set(params) == {"appHandle", "windowId"})
                request.update(method=method)
            elif method in ACTIONS:
                require(self.control(key) and previous and previous["token"] == token)
                require(not previous["signal"].is_set() and time.monotonic() < previous["expires"])
                request.update(prepare(method, params, previous))
        else:
            require(method == "listWindows")

        if request.get("system"):
            require(self.grants[key].get("system") is True and path in self.system_apps and not self.system_active)
            self.system_active = True
            try:
                result = await self.run_driver(ctx, key, request)
            finally:
                self.system_active = False
        else:
            require(not self.system_active or method not in (*ACTIONS, "activate"))
            result = await self.run_driver(ctx, key, request)
        if method == "listWindows":
            self.observed.pop(handle, None)
            previous = {tuple(t): k for k, t in self.windows.get(handle, {}).items()}
            ids = {previous.get(tuple(row["token"])) or secrets.token_hex(16): row for row in result}
            self.windows[handle] = {k: row["token"] for k, row in ids.items()}
            return [dict(windowId=k, appName=Path(path).stem,
                         **{field: row[field] for field in ("title", "bounds", "isOnScreen", "onCurrentSpace")})
                    for k, row in ids.items()]
        require(self.windows.get(handle, {}).get(params.get("windowId")) == token)
        if method in ACTIONS or method == "activate":
            return result
        snapshot = secrets.token_hex(16)
        geometry = result.pop("geometry") if method == "getState" else {
            k: result[k] for k in ("bounds", "dpi", "monitors") if k in result}
        foreground = result.pop("foreground", False)
        self.observed[handle] = dict(windowId=window, token=token, snapshotId=snapshot,
                                     signal=ctx.signal, expires=time.monotonic() + 30,
                                     geometry=geometry, elements=result.pop("elements", {}),
                                     options=request.get("options", {}), foreground=foreground,
                                     screenshot=method == "screenshot")
        if method == "getState":
            return dict(**result, appHandle=handle, windowId=window, snapshotId=snapshot,
                        focusedWindowId=window if foreground else None)
        block = self.host.mcp._build_image_block(result.pop("data"), "image/png", "screenshot")
        return {**result, "windowId": params["windowId"], "coordinateSpace": "screenshot-pixels",
                "mimeType": "image/png", "pixelWidth": block.attachment.width, "pixelHeight": block.attachment.height,
                "attachment": block.attachment.model_dump(exclude_none=True)}

    def render(self, args, value):
        blocks = super().render(args, value)
        if isinstance(value, dict) and "attachment" in value:
            blocks.append(ImageBlock(attachment=value["attachment"]))
        return blocks
