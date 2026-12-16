"""Local Cordis package adapter. No npm install, package scripts or host secrets."""
import asyncio
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

from dsh.contracts import HarnessError, TextBlock, ToolDefinition

FRONT = Path(__file__).resolve().parents[3] / "frontend"
ENTRY = "lib/cordis-entry.mjs"
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def environment():
    keep = {"SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "LANG", "LC_ALL"}
    return {k: v for k, v in os.environ.items() if k.upper() in keep}


def entrypoint(src, package):
    target = package.get("exports", {})
    if isinstance(target, dict) and "." in target:
        target = target["."]
    if isinstance(target, dict):
        target = target.get("import") or target.get("default")
    if isinstance(target, dict):
        target = target.get("default")
    for item in (target, package.get("main"), "lib/index.js", "index.js", "index.mjs", "index.cjs", "src/index.ts"):
        if not isinstance(item, str):
            continue
        path = (src / item).resolve()
        if src.resolve() not in path.parents:
            raise ValueError("插件入口必须位于包目录中。")
        if path.is_file() and path.suffix in {".js", ".mjs", ".cjs", ".ts", ".mts"}:
            return path
    if target or package.get("main"):
        raise ValueError("找不到已声明的插件入口。")
    return None


def bundle(src, dest, package):
    entry = entrypoint(src, package)
    if not entry:
        return False
    binary = FRONT / "node_modules" / "esbuild" / "bin" / "esbuild"
    if os.name == "nt":
        binary = FRONT / "node_modules" / "@esbuild" / "win32-x64" / "esbuild.exe"
    if not binary.is_file():
        raise ValueError("缺少 esbuild，请安装前端依赖。")
    # Resolve installed package dependencies at build time. Keep only the bundle and manifest.
    cmd = [str(binary), str(entry), "--bundle", "--platform=node", "--target=node22", "--format=esm",
           "--log-level=error", "--outfile=" + str(dest / ENTRY),
           '--banner:js=import{createRequire as _r}from"node:module";const require=_r(import.meta.url);']
    result = subprocess.run(cmd, env=environment(), timeout=25, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, creationflags=FLAGS)
    if result.returncode:
        raise ValueError("插件打包失败，请检查入口和本地依赖。" + result.stderr.decode(errors="replace")[:350])
    (dest / "package.json").write_text(json.dumps({"name": package.get("name"), "version": package.get("version"),
                                                   "type": "module"}), encoding="utf8")
    return True


class Worker:
    def __init__(self, directory, config):
        node = shutil.which("node")
        entry = (directory / ENTRY).resolve()
        if not node or not entry.is_file() or directory.resolve() not in entry.parents:
            raise ValueError("缺少 Node 或 Cordis 入口。")
        roots = [directory.resolve(), FRONT / "node_modules"]
        for raw in os.environ.get("DSH_PLUGIN_READ_ROOTS", "").split(os.pathsep):
            if raw and Path(raw).is_absolute():
                roots.append(Path(raw).resolve())
        cmd = [node, "--permission", "--max-old-space-size=128", *("--allow-fs-read=" + str(p) for p in roots),
               str(FRONT / "scripts/plugin-runtime.mjs"), str(entry)]
        self.proc = subprocess.Popen(cmd, cwd=directory, env=environment(), creationflags=FLAGS,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.lock = asyncio.Lock()
        self.closed = False
        self.disposers = []
        self.monitor = None
        try:
            info = self.request(dict(op="start", config=config), 6)
            self.tools = [RemoteTool(self, spec) for spec in info["tools"]]
            self.sections = [s for s in info["sections"] if s.strip()]
            if len(self.tools) > 128 or sum(len(s.encode()) for s in self.sections) > 32768:
                raise ValueError("插件贡献超过上限。")
        except BaseException:
            self.close()
            raise

    def request(self, message, timeout):
        if self.closed:
            raise HarnessError("插件已停止。", "PLUGIN_CLOSED")
        timer = threading.Timer(timeout, self.proc.kill)
        timer.daemon = True
        timer.start()
        try:
            self.proc.stdin.write(json.dumps(message, allow_nan=False).encode() + b"\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline((1 << 20) + 2)
            if not line.endswith(b"\n"):
                raise EOFError
            reply = json.loads(line)
            if "error" in reply:
                raise HarnessError(str(reply["error"])[:500], "PLUGIN_ERROR")
            return reply["result"]
        except (OSError, EOFError, ValueError, KeyError, TypeError):
            if self.proc.poll() is None:
                self.proc.kill()
            raise HarnessError("插件进程退出、超时或返回无效响应。", "PLUGIN_CRASH") from None
        finally:
            timer.cancel()

    def check(self, registry, previous=None):
        if self.closed or self.proc.poll() is not None:
            raise ValueError("插件进程已退出。")
        existing = previous.tools if previous else []
        names = set()
        for tool in self.tools:
            other = registry.resolve(tool.name)
            if tool.name in names or (other and other not in existing):
                raise ValueError("插件工具名冲突：" + tool.name)
            names.add(tool.name)

    def mount(self, scope, state):
        self.check(state.registry)
        scope.effect(self.close)
        for tool in self.tools:
            self.disposers.append(state.registry.register(tool))

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # synchronous boot also checks worker health on list and prompt assembly
        self.monitor = loop.call_later(.25, self._watch, loop)

    def _watch(self, loop):
        if not self.closed and self.proc.poll() is not None:
            self.close()
        if not self.closed:
            self.monitor = loop.call_later(.25, self._watch, loop)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.monitor:
            self.monitor.cancel()
        for dispose in self.disposers:
            dispose()
        try:
            if self.proc.poll() is None:
                # A blocked writer must not stall the event loop during teardown.
                if self.lock.locked():
                    timer = threading.Timer(.4, self.proc.kill)
                    timer.daemon = True
                    timer.start()
                else:
                    timer = None
                try:
                    self.proc.stdin.write(b'{"op":"stop"}\n')
                    self.proc.stdin.flush()
                    self.proc.wait(timeout=.45)
                finally:
                    if timer:
                        timer.cancel()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait()
        finally:
            self.proc.stdin.close()
            self.proc.stdout.close()


class RemoteTool(ToolDefinition):
    def __init__(self, worker, spec):
        self.worker = worker
        self.name = spec["name"]
        self.description = str(spec.get("description", ""))[:4096]
        self.parameters = spec.get("parameters") or {"type": "object", "properties": {}}
        if (not isinstance(self.parameters, dict) or self.parameters.get("type", "object") != "object"
                or not isinstance(self.parameters.get("properties", {}), dict)
                or len(json.dumps(self.parameters)) > 65536):
            raise ValueError("插件工具参数格式不受支持。")
        self.timeout_ms = min(60000, max(100, int(spec.get("timeout") or 30000)))
        self.to_schema()

    async def execute(self, args, exec_ctx):
        worker = self.worker
        async with worker.lock:
            if worker.closed or exec_ctx.signal.is_set():
                raise HarnessError("插件已停止或调用已取消。", "PLUGIN_CLOSED")
            payload = dict(op="call", name=self.name, args=args, context=dict(
                sessionId=exec_ctx.session_id, callId=exec_ctx.call_id, cwd=exec_ctx.cwd))
            call = asyncio.create_task(asyncio.to_thread(worker.request, payload, self.timeout_ms / 1000))
            abort = asyncio.create_task(exec_ctx.signal.wait())
            try:
                await asyncio.wait([call, abort], return_when=asyncio.FIRST_COMPLETED)
                if abort.done():
                    raise asyncio.CancelledError
                result = call.result()
                if worker.closed:
                    raise HarnessError("插件已卸载。", "PLUGIN_CLOSED")
                if result.get("blocks"):
                    exec_ctx.rendered_content = [TextBlock(text=b["text"]) for b in result["blocks"]]
                return result.get("value")
            except asyncio.CancelledError:
                worker.close()
                await asyncio.gather(call, return_exceptions=True)
                raise
            except HarnessError as error:
                if error.code == "PLUGIN_CRASH":
                    worker.close()
                raise
            finally:
                abort.cancel()


class Adapter:
    def __init__(self, directory):
        self.directory = directory
        self.worker = None

    def apply(self, scope, state, config):
        if not self.worker or self.worker.closed:
            self.worker = Worker(self.directory, config)
        try:
            self.worker.mount(scope, state)
        except Exception:
            self.worker.close()
            raise


async def prepare(directory, config):
    operation = asyncio.create_task(asyncio.to_thread(Worker, directory, config))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        def release(task):
            if not task.cancelled() and task.exception() is None:
                task.result().close()
        operation.add_done_callback(release)
        raise
