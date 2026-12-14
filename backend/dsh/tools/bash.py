"""Model-facing shell tool with Windows ACL restricted-token sandbox and Job ownership.

Counterpart of ``packages/shell/tool-bash`` / ``packages/shell/tool-pwsh`` +
``packages/shell/pwsh-sandbox`` + ``packages/sandbox/sandbox-windows-acl`` +
``packages/subprocess/win32-process``:

- On Windows, every spawned child is created suspended and assigned to an
  unnamed kill-on-close Windows Job Object before resume so cancellation,
  timeouts, and unexpected host crashes terminate the entire process tree.
- Under ``read-only`` and ``workspace-write`` on Windows, commands run under a
  ``WRITE_RESTRICTED`` Low-integrity primary token with workspace/private-temp
  ACL write capabilities; failures fail closed (never downgrading to the
  unrestricted host token).
- Sandbox denials report ``[sandbox: file access denied under <mode> mode]``
  plus the escalation hint; retries carrying ``sandbox_permissions`` and
  ``justification`` resolve one-shot approval through the session audit log.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import signal as signal_mod
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from ..contracts.errors import HarnessError
from ..contracts.tools import (
    GenericCallView,
    GenericResultView,
    TerminalCallView,
    TerminalResultView,
    ToolDefinition,
    ToolResult,
    ToolRunContext,
)
from ..sandbox.escalation import (
    escalation_hint_marker,
    escalation_schema_fields,
    resolve_tool_sandbox_policy,
    sandbox_denial_marker,
)
from ..sandbox.win32_process import (
    SpawnedWin32JobProcess,
    drain_pipe,
    spawn_piped_job_process,
)
from ..sandbox.windows_acl import (
    WindowsAclSandboxRunner,
    classify_windows_acl_denial,
)
from .errors import ToolArgsError
from .paths import resolve_local_path
from .schema import validate_json_schema

__all__ = ["BashTool", "DEFAULT_TIMEOUT_MS", "MAX_OUTPUT_CHARS", "parse_exit_status", "render_result", "terminal_view"]

DEFAULT_TIMEOUT_MS = 120_000
"""Default per-call command budget in milliseconds."""

MAX_TIMEOUT_MS = 3_600_000
"""Ceiling the tool accepts for a model-supplied ``timeout_ms``."""

MAX_OUTPUT_CHARS = 30_000
"""Bound on the retained stdout and stderr text of one call."""

MAX_STREAM_CHARS = 30_000
"""Bound on the characters read from one stream before the tail is kept."""

SHELLS = {
    "pwsh": ("pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"),
    "powershell": ("powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"),
    "cmd": ("cmd", "/c"),
    "bash": ("bash", "-c"),
    "sh": ("sh", "-c"),
}
"""Argv prefix per supported executor."""

_EXIT_MARKER = re.compile(r"\n\[exit code: (\d+)\]$")
_SIGNAL_MARKER = re.compile(r"\n\[killed by signal: ([^\]\n]+)\]$")

DESCRIPTION = (
    "Execute a shell command (`bash -c`, or `pwsh -Command` / `cmd /c` on Windows) and return its "
    "stdout/stderr. Each call runs in a fresh shell; pass `workdir` instead of using `cd`. "
    "Long output is truncated to its tail; the full output is saved to a file whose path is "
    "reported when available. Provide `description` before `command` in the arguments. "
    "Commands may run under a file sandbox; a blocked file operation is reported as "
    "`[sandbox: file access denied under <mode> mode]`, a policy denial: do not retry another way."
)


def _default_shell_for_platform() -> str:
    """Choose the default shell executor matching the current OS."""
    if sys.platform == "win32":
        return "pwsh"
    return "bash"


def _description_for_shell(shell: str) -> str:
    """Build a platform-accurate shell description so the model uses native syntax."""
    if shell in ("pwsh", "powershell"):
        return (
            "Execute a Windows PowerShell command (`pwsh -Command` / `powershell -Command`) and return its "
            "stdout/stderr. Use PowerShell syntax (e.g., `Get-ChildItem`, `Select-String`) rather than POSIX-only "
            "flags like `ls -la`. Each call runs in a fresh shell; pass `workdir` instead of using `cd`. "
            "Long output is truncated to its tail. Provide `description` before `command` in the arguments. "
            "Commands may run under a file sandbox; a blocked file operation is reported as "
            "`[sandbox: file access denied under <mode> mode]`, a policy denial: do not retry another way."
        )
    if shell == "cmd":
        return (
            "Execute a Windows cmd.exe command (`cmd /c`) and return its stdout/stderr. "
            "Each call runs in a fresh shell; pass `workdir` instead of using `cd`. "
            "Provide `description` before `command` in the arguments."
        )
    return DESCRIPTION


def parse_exit_status(text: str) -> tuple[str, int | None, str | None]:
    """Split a rendered result into its body and structured exit status."""
    signal = _SIGNAL_MARKER.search(text)
    if signal is not None and signal.group(1) is not None:
        return text[: signal.start()], None, signal.group(1)
    exit_code = _EXIT_MARKER.search(text)
    if exit_code is not None and exit_code.group(1) is not None:
        return text[: exit_code.start()], int(exit_code.group(1)), None
    return text, 0, None


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    """Keep the tail of one stream's text."""
    if len(text) <= limit:
        return text, False
    return text[-limit:], True


def _truncate_bytes(text: str, max_bytes: int) -> tuple[str, bool]:
    """Keep the UTF-8 tail of one stream within ``max_bytes`` without splitting codepoints."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    tail = encoded[-max_bytes:]
    # Skip leading UTF-8 continuation bytes (10xxxxxx) so decode stays lossless.
    idx = 0
    while idx < len(tail) and (tail[idx] & 0xC0) == 0x80:
        idx += 1
    return tail[idx:].decode("utf-8", errors="ignore"), True


def _stream_text(stream: dict[str, Any]) -> str:
    """Render one captured stream for the model."""
    if not stream.get("truncated"):
        return str(stream.get("text") or "")
    return f"{stream.get('text') or ''}\n[output truncated; full output: (unavailable)]"


def render_result(value: dict[str, Any]) -> str:
    """Render one completed run into the model-facing text."""
    if value.get("kind") == "background":
        return "Background job_id: " + value["job_id"]
    body = _stream_text(value.get("stdout") or {})
    stderr = _stream_text(value.get("stderr") or {})
    if stderr:
        if body and not body.endswith("\n"):
            body += "\n"
        body += f"[stderr]\n{stderr}"
    if not body:
        body = "(no output)"

    markers: list[str] = []
    if value.get("timedOut"):
        markers.append(f"[timed out after {value.get('timeoutMs')}ms]")
    signal = value.get("signal")
    exit_code = value.get("exitCode")
    if signal:
        markers.append(f"[killed by signal: {signal}]")
    elif exit_code not in (0, None):
        markers.append(f"[exit code: {exit_code}]")

    sandbox = value.get("sandbox")
    if isinstance(sandbox, dict) and sandbox.get("denied"):
        mode = sandbox.get("mode") or "workspace-write"
        markers.append(sandbox_denial_marker(mode))
        markers.append(escalation_hint_marker("command"))

    if not markers:
        return body
    if not body.endswith("\n"):
        body += "\n"
    return body + "\n".join(markers)


def terminal_view(text: str) -> dict[str, Any]:
    """Project one rendered result into the terminal card's wire fields."""
    body, exit_code, signal = parse_exit_status(text)
    return {"card": "terminal", "output": body, "exitCode": None if signal is not None else exit_code}


class BashTool(ToolDefinition):
    """Run one shell command under the session's sandbox policy."""

    result_card = "terminal"
    name = "bash"
    timeout_parameter = "timeout_ms"
    description = DESCRIPTION
    parameters = {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "required": True,
                "description": (
                    "Clear, concise description of what this command does in active voice, "
                    '5-10 words (shown in the UI). Examples: "ls" → "List files in current directory"; '
                    '"git status" → "Show working tree status".'
                ),
            },
            "command": {"type": "string", "required": True, "description": "The shell command to execute."},
            "run_in_background": {"type": "boolean", "description": "Return job_id and collect with job_output."},
            "timeout_ms": {
                "type": "number",
                "description": (
                    "Timeout in milliseconds. The executor applies its configured default and cap, "
                    "and kills the command on expiry."
                ),
            },
            "workdir": {
                "type": "string",
                "description": (
                    "Working directory for this command. Defaults to the session workspace; "
                    "a relative path is resolved against it."
                ),
            },
            **escalation_schema_fields("command"),
        },
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        shell: str | None = None,
        default_timeout_ms: int = DEFAULT_TIMEOUT_MS,
        max_output_chars: int = MAX_OUTPUT_CHARS,
        max_output_bytes: int | None = None,
    ) -> None:
        chosen = shell if shell is not None else _default_shell_for_platform()
        if chosen not in SHELLS:
            raise ValueError(f"unknown shell {chosen!r}; expected one of {', '.join(SHELLS)}")
        self._shell = chosen
        self.description = _description_for_shell(chosen)
        self._default_timeout_ms = default_timeout_ms
        self._max_output = max_output_chars
        self._max_output_bytes: int | None = max_output_bytes
        self._windows_acl = WindowsAclSandboxRunner()

    def configure(
        self,
        *,
        default_timeout_ms: int | None = None,
        max_output_bytes: int | None = None,
    ) -> None:
        """Update live command timeout and per-stream byte output ceiling."""
        if default_timeout_ms is not None and default_timeout_ms > 0:
            self._default_timeout_ms = min(int(default_timeout_ms), MAX_TIMEOUT_MS)
        if max_output_bytes is not None and max_output_bytes > 0:
            self._max_output_bytes = int(max_output_bytes)

    def _stream_cap(self) -> int:
        return max(MAX_STREAM_CHARS, self._max_output, self._max_output_bytes or 0)

    def _bound_stream(self, raw: str) -> tuple[str, bool]:
        if self._max_output_bytes is not None:
            return _truncate_bytes(raw, self._max_output_bytes)
        return _truncate(raw, self._max_output)

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        """Run one command and capture its bounded output."""
        violations: list[str] = []
        command = str(args.get("command") or "")
        description = str(args.get("description") or "")
        if command.strip() == "":
            violations.append("command must be a non-empty string")
        if description.strip() == "":
            violations.append("description must be a non-empty string")
        timeout_ms = args.get(self.timeout_parameter)
        if timeout_ms is not None:
            if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms <= 0:
                violations.append(f"{self.timeout_parameter} must be a positive integer, got {timeout_ms!r}")
            elif timeout_ms > MAX_TIMEOUT_MS:
                violations.append(f"{self.timeout_parameter} must be no greater than {MAX_TIMEOUT_MS}")
        if violations:
            raise ToolArgsError(violations)

        if getattr(exec_ctx, "sandbox_policy", None) is not None:
            sandbox_policy = await resolve_tool_sandbox_policy(self.name, args, exec_ctx, subject="command")
        else:
            from ..sandbox.roots import SandboxExecutionPolicy

            sandbox_policy = SandboxExecutionPolicy(
                mode="danger-full-access",
                workspace_root=str(exec_ctx.cwd or "."),
                session_id=exec_ctx.session_id or None,
            )
        budget = int(timeout_ms) if isinstance(timeout_ms, int) and not isinstance(timeout_ms, bool) else self._default_timeout_ms
        cwd = self._workdir(exec_ctx, args.get("workdir"))
        prefix = self._executor()
        env = os.environ.copy()
        env.setdefault("DSH_SESSION_ID", exec_ctx.session_id)

        executor = self._execute_windows if sys.platform == "win32" else self._execute_posix
        options = dict(prefix=prefix, command=command, cwd=cwd, env=env,
                       budget=budget, sandbox_policy=sandbox_policy)
        if args.get("run_in_background"):
            if not getattr(self, "jobs", None):
                raise HarnessError("Background jobs unavailable", "INVALID_REQUEST")
            detached = replace(exec_ctx, signal=asyncio.Event())

            async def produce(emit):
                result = await executor(**options, exec_ctx=detached)
                for line in render_result(result).splitlines():
                    emit(line)
                return result["exitCode"] if result["exitCode"] is not None else 1

            record = self.jobs.submit(exec_ctx.session_id, description, str(cwd), self.name, produce, context=exec_ctx)
            return {"kind": "background", "job_id": record.id, "cwd": str(cwd)}
        return await executor(**options, exec_ctx=exec_ctx)

    async def _execute_windows(
        self,
        *,
        prefix: tuple[str, ...],
        command: str,
        cwd: Path,
        env: dict[str, str],
        budget: int,
        sandbox_policy: Any,
        exec_ctx: ToolRunContext,
    ) -> dict[str, Any]:
        exe = shutil.which(prefix[0]) or prefix[0]
        argv = [*prefix[1:], command]
        mode = sandbox_policy.mode
        cleanup: Callable[[], None] | None = None
        proc: SpawnedWin32JobProcess
        if mode == "danger-full-access":
            proc = spawn_piped_job_process(exe, argv, str(cwd), env=env, token=None)
        else:
            proc, cleanup = self._windows_acl.spawn_confined(
                command=exe,
                args=argv,
                cwd=str(cwd),
                workspace_root=sandbox_policy.workspace_root,
                mode=mode,
                env=env,
            )

        loop = asyncio.get_running_loop()
        timed_out = False
        aborted = False
        out_raw = ""
        err_raw = ""
        stream_cap = self._stream_cap()
        readers = asyncio.gather(
            loop.run_in_executor(None, drain_pipe, proc.stdout_read, stream_cap),
            loop.run_in_executor(None, drain_pipe, proc.stderr_read, stream_cap),
        )
        wait_task = asyncio.ensure_future(loop.run_in_executor(None, proc.wait_exit))
        abort_task: asyncio.Task[bool] | None = (
            asyncio.create_task(exec_ctx.signal.wait()) if exec_ctx.signal is not None else None
        )
        try:
            if abort_task is not None:
                done, _pending = await asyncio.wait(
                    {wait_task, abort_task},
                    timeout=budget / 1000,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    timed_out = True
                    proc.terminate(1)
                elif abort_task in done and wait_task not in done:
                    aborted = True
                    proc.terminate(1)
            else:
                await asyncio.wait_for(wait_task, timeout=budget / 1000)
        except asyncio.TimeoutError:
            timed_out = True
            proc.terminate(1)
        except asyncio.CancelledError:
            aborted = True
            proc.terminate(1)
            raise
        finally:
            if abort_task is not None and not abort_task.done():
                abort_task.cancel()
                with contextlib.suppress(BaseException):
                    await abort_task
            # Closing the Job handle terminates any lingering detached descendants.
            proc.close_job()
            if not wait_task.done():
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(wait_task, timeout=5)
            out_raw, err_raw = await _settle_readers(readers)
            if cleanup is not None:
                cleanup()

        if exec_ctx.aborted:
            aborted = True

        out_text, out_cut = self._bound_stream(out_raw)
        err_text, err_cut = self._bound_stream(err_raw)
        exit_code = None if timed_out else proc.returncode
        sandbox_payload: dict[str, Any] = {
            "mode": mode,
            "denied": False if mode == "danger-full-access" else classify_windows_acl_denial(exit_code, err_text),
        }
        if mode != "danger-full-access":
            sandbox_payload["enforcement"] = "partial"
        return {
            "kind": "foreground",
            "cwd": str(cwd),
            "exitCode": exit_code,
            "signal": None,
            "timedOut": timed_out,
            "aborted": aborted,
            "timeoutMs": budget,
            "stdout": {"text": out_text, "truncated": out_cut},
            "stderr": {"text": err_text, "truncated": err_cut},
            "sandbox": sandbox_payload,
        }

    async def _execute_posix(
        self,
        *,
        prefix: tuple[str, ...],
        command: str,
        cwd: Path,
        env: dict[str, str],
        budget: int,
        sandbox_policy: Any,
        exec_ctx: ToolRunContext,
    ) -> dict[str, Any]:
        process = await asyncio.create_subprocess_exec(
            *prefix,
            command,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        timed_out = False
        aborted = False
        stream_cap = self._stream_cap()
        readers = asyncio.gather(
            _read_stream(process.stdout, stream_cap),
            _read_stream(process.stderr, stream_cap),
        )
        wait_task = asyncio.create_task(process.wait())
        abort_task: asyncio.Task[bool] | None = (
            asyncio.create_task(exec_ctx.signal.wait()) if exec_ctx.signal is not None else None
        )
        try:
            if abort_task is not None:
                done, _pending = await asyncio.wait(
                    {wait_task, abort_task},
                    timeout=budget / 1000,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    timed_out = True
                    await _terminate(process)
                elif abort_task in done and wait_task not in done:
                    aborted = True
                    await _terminate(process)
            else:
                await asyncio.wait_for(wait_task, timeout=budget / 1000)
        except asyncio.TimeoutError:
            timed_out = True
            await _terminate(process)
        except asyncio.CancelledError:
            aborted = True
            await _terminate(process)
            raise
        finally:
            if abort_task is not None and not abort_task.done():
                abort_task.cancel()
                with contextlib.suppress(BaseException):
                    await abort_task
            if not wait_task.done():
                wait_task.cancel()
                with contextlib.suppress(BaseException):
                    await wait_task
            out_raw, err_raw = await _settle_readers(readers)
        if exec_ctx.aborted:
            aborted = True

        out_text, out_cut = self._bound_stream(out_raw)
        err_text, err_cut = self._bound_stream(err_raw)
        exit_code = None if timed_out else process.returncode
        return {
            "kind": "foreground",
            "cwd": str(cwd),
            "exitCode": exit_code,
            "signal": None,
            "timedOut": timed_out,
            "aborted": aborted,
            "timeoutMs": budget,
            "stdout": {"text": out_text, "truncated": out_cut},
            "stderr": {"text": err_text, "truncated": err_cut},
            "sandbox": {"mode": sandbox_policy.mode, "denied": False},
        }

    def _executor(self) -> tuple[str, ...]:
        """Resolve the argv prefix of an executor that exists on this host."""
        order = [self._shell, *[name for name in SHELLS if name != self._shell]]
        for name in order:
            prefix = SHELLS[name]
            if shutil.which(prefix[0]):
                return prefix
        raise HarnessError(
            f"no shell executor is available; tried {', '.join(SHELLS)}",
            "SHELL_UNAVAILABLE",
        )

    def _workdir(self, exec_ctx: ToolRunContext, raw: Any) -> Path:
        """Resolve the per-call working directory against the session cwd."""
        if isinstance(raw, str) and raw.strip() != "":
            return resolve_local_path(exec_ctx.cwd, raw, label="workdir")
        return resolve_local_path(exec_ctx.cwd, ".", label="cwd")

    def render(self, args: Any, value: Any) -> list[Any]:
        from ..contracts.messages import TextBlock

        return [TextBlock(text=render_result(value))]

    def presentation_meta(self, args: Any, value: Any) -> Any:
        return {**terminal_view(render_result(value)), "cwd": value.get("cwd")}

    def validate_output(self, args: Any, value: Any) -> None:
        if value.get("kind") == "background" and value.get("job_id"):
            return
        violations = validate_json_schema(self._output_schema(), value)
        if violations:
            from ..contracts.errors import ToolOutputError

            raise ToolOutputError(self.name, violations)

    def present_call(self, args: Any) -> GenericCallView | TerminalCallView:
        workdir = args.get("workdir")
        return TerminalCallView(
            title=str(args.get("command") or ""),
            description=args.get("description"),
            cwd=workdir if isinstance(workdir, str) else None,
        )

    def present_result(self, args: Any, result: ToolResult) -> GenericResultView | TerminalResultView:
        block = result.content[0] if len(result.content) == 1 else None
        if block is None or block.type != "text":
            return GenericResultView()
        raw = block.text
        if result.isError:
            return GenericResultView(content=[_fenced(raw)])
        return TerminalResultView(**terminal_view(raw))

    @staticmethod
    def _output_schema() -> dict[str, Any]:
        stream = {
            "type": "object",
            "additionalProperties": False,
            "required": ["text", "truncated"],
            "properties": {"text": {"type": "string"}, "truncated": {"type": "boolean"}},
        }
        sandbox_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["mode", "denied"],
            "properties": {
                "mode": {"type": "string"},
                "denied": {"type": "boolean"},
                "enforcement": {"type": "string"},
            },
        }
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["cwd", "exitCode", "signal", "timedOut", "aborted", "timeoutMs", "stdout", "stderr"],
            "properties": {
                "kind": {"type": "string"},
                "cwd": {"type": "string"},
                "exitCode": {"type": ["integer", "null"]},
                "signal": {"type": ["string", "null"]},
                "timedOut": {"type": "boolean"},
                "aborted": {"type": "boolean"},
                "timeoutMs": {"type": "number"},
                "stdout": stream,
                "stderr": stream,
                "sandbox": sandbox_schema,
            },
        }


def _fenced(text: str) -> Any:
    from ..contracts.messages import TextBlock

    return TextBlock(text=f"```console\n{text.rstrip()}\n```")


async def _settle_readers(readers: "asyncio.Future[tuple[str, str]]") -> tuple[str, str]:
    try:
        return await asyncio.wait_for(readers, timeout=5)
    except asyncio.TimeoutError:
        readers.cancel()
        return ("", "")
    except asyncio.CancelledError:
        readers.cancel()
        raise


async def _read_stream(stream: asyncio.StreamReader | None, limit: int) -> str:
    if stream is None:
        return ""
    chunks: list[bytes] = []
    size = 0
    while True:
        block = await stream.read(65_536)
        if not block:
            break
        chunks.append(block)
        size += len(block)
        while size > limit * 4 and len(chunks) > 1:
            size -= len(chunks.pop(0))
    return b"".join(chunks).decode("utf-8", "replace")


async def _terminate(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    if sys.platform != "win32" and process.pid:
        try:
            os.killpg(process.pid, signal_mod.SIGKILL)
        except ProcessLookupError:
            return
        except Exception:
            pass
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            return
    with contextlib.suppress(Exception):
        await asyncio.wait_for(process.wait(), timeout=5)


class PwshTool(BashTool):
    """Run a fresh PowerShell command under the same policy as other shell tools."""

    name = "pwsh"
    timeout_parameter = "timeoutMs"
    parameters = {
        **BashTool.parameters,
        "properties": {
            ("timeoutMs" if name == "timeout_ms" else name): spec
            for name, spec in BashTool.parameters["properties"].items()
        },
    }

    def __init__(self) -> None:
        super().__init__(shell="pwsh")

    def _executor(self) -> tuple[str, ...]:
        for name in ("pwsh", "powershell"):
            prefix = SHELLS[name]
            if shutil.which(prefix[0]):
                return prefix
        raise HarnessError(
            "no PowerShell executable (pwsh or powershell) was found on PATH",
            "SHELL_UNAVAILABLE",
        )


TOOLS: list[ToolDefinition] = [BashTool()]
"""Module-level defaults registered by :data:`dsh.tools.TOOLS`."""


def create_tools(**options: Any) -> list[ToolDefinition]:
    return [BashTool(**options)]
