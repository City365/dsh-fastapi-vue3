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
    assets = src / "assets"
    if assets.is_dir() and package.get("name") == "@deepseek-ai/dsh-skill-office":
        shutil.copytree(assets, dest / "assets")
    (dest / "package.json").write_text(json.dumps({"name": package.get("name"), "version": package.get("version"),
                                                   "type": "module"}), encoding="utf8")
    return True


def compile_preset(src, dest):
    node = shutil.which("node")
    if not node:
        raise ValueError("缺少 Node 运行环境。")
    result = subprocess.run([node, str(FRONT / "scripts/compile-preset.mjs"), str(src), str(dest / ENTRY)],
                            env=environment(), timeout=25, capture_output=True, creationflags=FLAGS)
    if result.returncode:
        error = result.stderr.decode(errors="replace").splitlines()
        reason = next((s for s in error if s.startswith("Error:")), "请检查组合清单、路径及本地依赖")
        raise ValueError("预设组合加载失败：" + reason[:300])
    info = json.loads(result.stdout)
    (dest / "preset.json").write_bytes(result.stdout)
    return info


class Worker:
    def __init__(self, directory, config, plane):
        self.plane = plane
        self.dependents = set()
        self.dependencies = dict(plane.services)
        self.io_lock = threading.Lock()
        node = shutil.which("node")
        entry = (directory / ENTRY).resolve()
        if not node or not entry.is_file() or directory.resolve() not in entry.parents:
            raise ValueError("缺少 Node 或 Cordis 入口。")
        roots = [directory.resolve(), FRONT / "node_modules"]
        if plane.preset:
            grants = json.loads(os.environ.get("DSH_PLUGIN_PRESET_READ_ROOTS", "{}"))
            paths = grants.get(plane.preset, []) if isinstance(grants, dict) else []
            if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
                raise ValueError("预设插件读取权限必须是绝对路径列表。")
        else:
            paths = os.environ.get("DSH_PLUGIN_READ_ROOTS", "").split(os.pathsep)
        for raw in paths:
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
            descriptor = directory / "preset.json"
            self.composition = json.loads(descriptor.read_bytes()) if descriptor.is_file() else None
            available = {k: v.services[k] for k, v in self.dependencies.items()}
            info = self.request(dict(op="start", config=config, available=available, composition=bool(self.composition)), 6)
            self.dependencies = {key: self.dependencies[key] for key in info["dependencies"]}
            self.services = info["services"]
            self.skills = {v["name"]: str(v.get("description", ""))[:500] for v in info["skills"]}
            if len(self.skills) > 64 or any(not isinstance(k, str) or len(k) > 100 for k in self.skills):
                raise ValueError("插件技能清单超过上限。")
            self.tools = [RemoteTool(self, spec) for spec in info["tools"]]
            self.sections = [s for s in info["sections"] if s.strip()]
            if len(self.tools) > 128 or sum(len(s.encode()) for s in self.sections) > 32768:
                raise ValueError("插件贡献超过上限。")
        except BaseException:
            self.close()
            raise

    def request(self, message, timeout, *, caller=None):
        # RPC only travels to already active providers. A single writer owns each pipe.
        if not self.io_lock.acquire(timeout=timeout):
            raise HarnessError("服务忙。", "PLUGIN_BUSY")
        try:
            return self._exchange(message, timeout, caller)
        finally:
            self.io_lock.release()

    def _exchange(self, message, timeout, caller=None):
        if self.closed:
            raise HarnessError("插件已停止。", "PLUGIN_CLOSED")
        timer = threading.Timer(timeout, self.proc.kill)
        timer.daemon = True
        timer.start()
        try:
            while True:
                self.proc.stdin.write(json.dumps(message, allow_nan=False).encode() + b"\n")
                self.proc.stdin.flush()
                line = self.proc.stdout.readline((1 << 20) + 2)
                if not line.endswith(b"\n"):
                    raise EOFError
                reply = json.loads(line)
                if "rpc" not in reply:
                    break
                rpc = reply["rpc"]
                message = dict(op="response", id=rpc["id"])
                try:
                    if "callback" in rpc:
                        if caller is None:
                            raise KeyError("No active caller")
                        # The outer request already owns the caller pipe.
                        message["value"] = caller._exchange(
                            dict(op="callback", callback=rpc["callback"], args=rpc["args"]), min(timeout, 5))
                    else:
                        provider = self.dependencies[rpc["service"]]
                        message["value"] = provider.request(
                            dict(op="service", service=rpc["service"], method=rpc["method"],
                                 args=rpc["args"], callbacks=rpc.get("callbacks", [])),
                            min(timeout, 5), caller=self)
                except (KeyError, HarnessError) as exc:
                    message["error"] = str(exc)[:500]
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
        if self.composition:
            if self.composition["id"] != self.plane.preset:
                raise ValueError("预设标识与安装范围不一致。")
            if not previous and any(p.id == self.plane.preset for p in self.plane.state.presets.list()):
                raise ValueError("预设标识已被使用。")
        self.plane.check(self, previous)
        existing = previous.tools if previous else []
        names = set()
        for tool in self.tools:
            other = registry.resolve(tool.name)
            if tool.name in names or (other and other not in existing):
                raise ValueError("插件工具名冲突：" + tool.name)
            names.add(tool.name)

    def mount(self, scope, state):
        self.check(self.plane.registry)
        scope.effect(self.close)
        if self.composition:
            from dsh.preset import AgentPreset

            item = self.composition
            preset = AgentPreset(id=item["id"], name=item["name"], description=item["description"],
                                 systemPrompt="", builtin=False, allowMcpTools=False, allowSkills=False,
                                 allowedTools=tuple(tool.name for tool in self.tools))
            self.disposers.append(state.presets.register(preset))
        self.plane.publish(self)
        for tool in self.tools:
            self.disposers.append(self.plane.registry.register(tool))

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
        for child in tuple(self.dependents):
            child.close()
        for dispose in self.disposers:
            dispose()
        try:
            if self.proc.poll() is None:
                # A blocked writer must not stall the event loop during teardown.
                if self.io_lock.locked():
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
            if self.proc.poll() is None:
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
        if worker.plane.preset and (not worker.plane.accepts(exec_ctx.session)
                                    or exec_ctx.session.id != exec_ctx.session_id
                                    or not worker.plane.state._is_tool_allowed_by_preset(exec_ctx.session, self.name)[0]):
            raise HarnessError("智能体无权访问此工具。", "PERMISSION_DENIED")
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
    def __init__(self, directory, plane):
        self.plane = plane
        self.directory = directory
        self.worker = None

    def apply(self, scope, state, config):
        if not self.worker or self.worker.closed:
            self.worker = Worker(self.directory, config, self.plane)
        try:
            self.worker.mount(scope, state)
        except Exception:
            self.worker.close()
            raise


async def prepare(directory, config, plane):
    operation = asyncio.create_task(asyncio.to_thread(Worker, directory, config, plane))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        def release(task):
            if not task.cancelled() and task.exception() is None:
                task.result().close()
        operation.add_done_callback(release)
        raise
