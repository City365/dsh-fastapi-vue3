"""Local Cordis package adapter. No npm install, package scripts or host secrets."""
import asyncio
import json
import os
import queue
import shutil
import subprocess
import uuid
from contextlib import suppress
from pathlib import Path

from dsh.contracts import HarnessError, TextBlock, ToolDefinition

from .channel import Channel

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
        node = shutil.which("node")
        entry = (directory / ENTRY).resolve()
        if not node or not entry.is_file() or directory.resolve() not in entry.parents:
            raise ValueError("缺少 Node 或 Cordis 入口。")
        roots = [directory.resolve(), FRONT / "node_modules", FRONT / "scripts/plugin-channel.mjs"]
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
        self.closed = False
        self.disposers = []
        self.monitor = None
        self.channel = Channel(self)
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

    def request(self, message, timeout):
        try:
            reply = self.channel.begin(message).result(timeout)
        except TimeoutError:
            if self.proc.poll() is None:
                self.proc.kill()
            raise HarnessError("插件调用超时。", "PLUGIN_CRASH") from None
        except (queue.Full, ValueError, TypeError):
            raise HarnessError("插件消息无效或通道繁忙。", "PLUGIN_ERROR") from None
        return self.unpack(reply)

    @staticmethod
    def unpack(reply):
        if "error" in reply:
            code = "PLUGIN_CRASH" if reply.get("crash") else "PLUGIN_ERROR"
            raise HarnessError(str(reply["error"])[:500], code)
        return reply["result"]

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
                if not self.channel.ended:
                    self.channel.send({"op": "stop"})
                self.proc.wait(timeout=.45)
        except (OSError, queue.Full, subprocess.TimeoutExpired):
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait()
        finally:
            self.channel.finish()
            self.channel.reader.join(.2)
            self.channel.writer.join(.2)
            # Windows may report EINVAL flushing a buffered pipe after peer exit.
            # Preserve the original failure and still close the other endpoint.
            for pipe in (self.proc.stdin, self.proc.stdout):
                with suppress(OSError):
                    pipe.close()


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
        if worker.closed or exec_ctx.signal.is_set():
            raise HarnessError("插件已停止或调用已取消。", "PLUGIN_CLOSED")
        token = uuid.uuid4().hex
        payload = dict(op="call", token=token, name=self.name, args=args, context=dict(
            sessionId=exec_ctx.session_id, callId=exec_ctx.call_id, cwd=exec_ctx.cwd))
        try:
            call = asyncio.wrap_future(worker.channel.begin(payload))
        except (queue.Full, ValueError, TypeError):
            raise HarnessError("插件消息无效或通道繁忙。", "PLUGIN_ERROR") from None
        abort = asyncio.create_task(exec_ctx.signal.wait())
        try:
            done, _ = await asyncio.wait([call, abort], timeout=self.timeout_ms / 1000,
                                         return_when=asyncio.FIRST_COMPLETED)
            if not done:
                raise TimeoutError
            if abort in done:
                raise asyncio.CancelledError
            result = worker.unpack(call.result())
            if worker.closed:
                raise HarnessError("插件已卸载。", "PLUGIN_CLOSED")
            if result.get("blocks"):
                exec_ctx.rendered_content = [TextBlock(text=b["text"]) for b in result["blocks"]]
            return result.get("value")
        except (asyncio.CancelledError, TimeoutError) as error:
            if not call.done() and not worker.closed:
                try:
                    worker.channel.send(dict(op="cancel", token=token))
                    await asyncio.wait_for(asyncio.shield(call), 1)
                except (queue.Full, TimeoutError):
                    # Synchronous code blocking the worker cannot process cancellation.
                    worker.close()
            if isinstance(error, TimeoutError):
                raise HarnessError("插件调用超时。", "PLUGIN_ERROR") from None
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
