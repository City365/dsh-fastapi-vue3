"""Session-scoped persistent shell tool for the ``minimal`` agent preset.

Counterpart of ``packages/shell/tool-pwsh-persistent`` (Windows) and
``packages/shell/tool-bash-persistent`` (POSIX) + ``packages/bundle/web-app/presets/minimal.patch.yml``:

- Each DSH session owns an isolated long-lived shell process (PowerShell on
  Windows, Bash on POSIX) that preserves working directory, environment
  variables, shell variables, and functions across tool calls and turns.
- Commands are framed with per-call cryptographic nonce markers so stdout/stderr
  and exit status are captured deterministically without restarting the shell.
- Shell exits, timeouts, and aborts reset the session's shell cleanly so the
  next invocation starts fresh from the session workspace.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import signal as signal_mod
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..contracts.errors import HarnessError
from ..contracts.messages import TextBlock
from ..contracts.tools import (
    GenericCallView,
    GenericResultView,
    TerminalCallView,
    TerminalResultView,
    ToolDefinition,
    ToolResult,
    ToolRunContext,
)
from .errors import ToolArgsError

__all__ = [
    "DEFAULT_PERSISTENT_MAX_OUTPUT_CHARS",
    "DEFAULT_PERSISTENT_TIMEOUT_MS",
    "MINIMAL_BASH_DESCRIPTION",
    "MINIMAL_PWSH_DESCRIPTION",
    "PersistentShellManager",
    "PersistentShellTool",
    "ShellDialect",
    "default_minimal_shell_dialect",
    "default_minimal_shell_tool_name",
    "quote_for_bash",
    "quote_for_pwsh",
]

ShellDialect = Literal["pwsh", "bash"]

DEFAULT_PERSISTENT_TIMEOUT_MS = 300_000
"""Default per-command deadline matching ``minimal.patch.yml`` (300s)."""

DEFAULT_PERSISTENT_MAX_OUTPUT_CHARS = 16_000
"""Default output character cap matching ``tool-pwsh-persistent`` / ``tool-bash-persistent``."""

_MAX_BUFFER_CHARS = 512_000
"""Upper bound on per-command retained output buffer while scanning for completion markers."""

MINIMAL_BASH_DESCRIPTION = (
    "Run commands in a bash shell\n"
    '* When invoking this tool, the contents of the "command" parameter does NOT need to be XML-escaped.\n'
    "* Network access depends on the task environment. Prefer configured mirrors/proxies when they are available.\n"
    "* State is persistent across command calls and discussions with the user.\n"
    "* To inspect a particular line range of a file, e.g. lines 10-25, try 'sed -n 10,25p /path/to/the/file'.\n"
    "* Please avoid commands that may produce a very large amount of output.\n"
    "* Please run long lived commands in the background, e.g. 'sleep 10 &' or start a server in the background."
)

MINIMAL_PWSH_DESCRIPTION = (
    "Run commands in a PowerShell shell\n"
    '* When invoking this tool, the contents of the "command" parameter does NOT need to be XML-escaped.\n'
    "* You don't have access to the internet via this tool.\n"
    "* State is persistent across command calls and discussions with the user.\n"
    "* Use native Windows paths (C:\\...) and $env:NAME variables; this is PowerShell, not bash.\n"
    "* Please avoid commands that may produce a very large amount of output.\n"
    "* Please run long lived commands in the background, e.g. 'Start-Job' or start a server with Start-Process."
)

_TRUNCATED_PWSH = (
    "<response clipped><NOTE>To save on context only part of this file has been shown to you. "
    "You should retry this tool after you have searched inside the file with Select-String in "
    "order to find the line numbers of what you are looking for.</NOTE>"
)
_TRUNCATED_BASH = (
    "<response clipped><NOTE>To save on context only part of this file has been shown to you. "
    "You should retry this tool after you have searched inside the file with `grep -n` in "
    "order to find the line numbers of what you are looking for.</NOTE>"
)
_LOST_PREFIX_MESSAGE = (
    "<response clipped><NOTE>The beginning of this command output was dropped by the terminal "
    "scrollback limit. The following text is the earliest retained output.</NOTE>\n"
)

_PWSH_INIT_LINE = (
    "[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "$ProgressPreference = 'SilentlyContinue'\n"
)


def default_minimal_shell_dialect() -> ShellDialect:
    """Return the platform-native persistent shell dialect matching ``minimal.patch.yml``."""
    return "pwsh" if sys.platform == "win32" else "bash"


def default_minimal_shell_tool_name() -> str:
    """Return the model-facing persistent shell tool name for the current platform."""
    return "pwsh" if sys.platform == "win32" else "bash"


def quote_for_pwsh(value: str) -> str:
    """Escape a PowerShell command for one-line double-quoted ``Invoke-Expression`` framing."""
    return (
        value.replace("`", "``")
        .replace('"', '`"')
        .replace("$", "`$")
        .replace("\r", "")
        .replace("\n", "`n")
        .replace("\x1b", "`e")
    )


def quote_for_bash(value: str) -> str:
    """Escape a bash command as a single-line ANSI-C ``$'...'`` string."""
    return (
        "$'"
        + value.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        + "'"
    )


def _quote_for_posix_sh(value: str) -> str:
    """Escape a command for POSIX ``sh`` single-quoted string."""
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _resolve_shell_argv(dialect: ShellDialect) -> tuple[list[str], bool]:
    """Resolve ``(argv, supports_ansi_c_quoting)`` for ``dialect``."""
    if dialect == "pwsh":
        for name in ("pwsh", "powershell"):
            exe = shutil.which(name)
            if exe:
                return ([exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"], False)
        raise HarnessError(
            "no PowerShell executable (pwsh or powershell) was found on PATH",
            "SHELL_UNAVAILABLE",
        )
    bash_exe = shutil.which("bash")
    if bash_exe:
        return ([bash_exe, "--norc", "--noprofile"], True)
    sh_exe = shutil.which("sh")
    if sh_exe:
        return ([sh_exe], False)
    raise HarnessError("no POSIX shell (bash or sh) was found on PATH", "SHELL_UNAVAILABLE")


def _wrap_command(
    dialect: ShellDialect,
    command: str,
    start_marker: str,
    end_marker: str,
    *,
    ansi_c: bool = True,
) -> str:
    if dialect == "pwsh":
        body = quote_for_pwsh(command)
        return (
            f"Write-Output '{start_marker}'; "
            "$LASTEXITCODE = $null; $__s = 1; "
            f'try {{ Invoke-Expression "{body}"; $__ok = $? }} '
            "catch { Write-Output ($_ | Out-String); $__ok = $false }; "
            "if ($null -ne $LASTEXITCODE) { $__s = [int]$LASTEXITCODE } "
            "else { $__s = if ($__ok) { 0 } else { 1 } }; "
            f"Write-Output ('{end_marker}' + $__s)\n"
        )
    if ansi_c:
        return (
            f"printf '%s\\n' {quote_for_bash(start_marker)}; "
            f"eval -- {quote_for_bash(command)}; "
            "__dsh_persistent_bash_status=$?; "
            f"printf '%s%s\\n' {quote_for_bash(end_marker)} \"$__dsh_persistent_bash_status\"\n"
        )
    return (
        f"printf '%s\\n' {_quote_for_posix_sh(start_marker)}; "
        f"eval -- {_quote_for_posix_sh(command)}; "
        "__dsh_persistent_bash_status=$?; "
        f"printf '%s%s\\n' {_quote_for_posix_sh(end_marker)} \"$__dsh_persistent_bash_status\"\n"
    )


def _trim_output(text: str, dialect: ShellDialect, max_chars: int, *, incomplete: bool = False) -> str:
    clip_msg = _TRUNCATED_PWSH if dialect == "pwsh" else _TRUNCATED_BASH
    if len(text) <= max_chars and not incomplete:
        rendered = text
    elif len(text) <= max_chars:
        rendered = text + clip_msg
    else:
        rendered = text[:max_chars] + clip_msg
    if incomplete and text:
        return _LOST_PREFIX_MESSAGE + rendered
    return rendered


def _append_marker(content: str, marker: str | None) -> str:
    if not marker:
        return content
    return marker if not content else f"{content}\n{marker}"


def _render_completed(
    text: str,
    exit_code: int,
    *,
    dialect: ShellDialect,
    max_chars: int,
    incomplete: bool = False,
) -> str:
    rendered = _trim_output(text, dialect, max_chars, incomplete=incomplete)
    if dialect == "pwsh":
        marker = f"[exit code: {exit_code}]" if exit_code != 0 else None
    else:
        marker = f"[Command finished with exit code {exit_code}]"
    return _append_marker(rendered, marker)


def _reset_notice(dialect: ShellDialect) -> str:
    label = "pwsh" if dialect == "pwsh" else "bash"
    return (
        f"The persistent {label} shell was reset; the next {label} call starts "
        "from the workspace with a fresh current directory and environment."
    )


async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
    """Terminate the shell and any child processes it spawned."""
    if proc.stdin is not None:
        with contextlib.suppress(Exception):
            proc.stdin.close()
    if proc.returncode is not None:
        return
    pid = proc.pid
    if sys.platform == "win32" and pid:
        # Kill the full process tree so spawned children do not hold pipes open.
        with contextlib.suppress(Exception):
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/T",
                "/F",
                "/PID",
                str(pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(killer.wait(), timeout=3.0)
    elif sys.platform != "win32" and pid:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pid, signal_mod.SIGKILL)
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        with contextlib.suppress(Exception):
            transport.close()


@dataclass
class _CommandOutcome:
    text: str
    exit_code: int | None
    cwd: str


class _PersistentShellProcess:
    """One live persistent shell process bound to a single DSH session."""

    def __init__(
        self,
        *,
        session_id: str,
        dialect: ShellDialect,
        cwd: str,
        proc: asyncio.subprocess.Process,
        ansi_c: bool,
    ) -> None:
        self.session_id = session_id
        self.dialect = dialect
        self.cwd = cwd
        self.proc = proc
        self.ansi_c = ansi_c
        self.closed = False

    @property
    def alive(self) -> bool:
        return not self.closed and self.proc.returncode is None

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        await _terminate_process_tree(self.proc)


class PersistentShellManager:
    """Lifecycle owner for session-scoped persistent shells used by ``minimal`` preset."""

    def __init__(self) -> None:
        self._shells: dict[str, _PersistentShellProcess] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    def has_live_shell(self, session_id: str) -> bool:
        """Return ``True`` when ``session_id`` currently holds a live persistent shell."""
        shell = self._shells.get(session_id)
        return shell is not None and shell.alive

    async def _ensure_shell(
        self,
        session_id: str,
        *,
        dialect: ShellDialect,
        cwd: str,
    ) -> _PersistentShellProcess:
        existing = self._shells.get(session_id)
        if existing is not None and existing.alive and existing.dialect == dialect:
            return existing
        if existing is not None:
            await existing.close()
            self._shells.pop(session_id, None)

        argv, ansi_c = _resolve_shell_argv(dialect)
        resolved_cwd = str(Path(cwd).expanduser().resolve()) if cwd else str(Path.cwd())
        env = os.environ.copy()
        env["DSH_SHELL"] = "1"
        env["DSH_SESSION_ID"] = session_id
        env.setdefault("PAGER", "cat")
        env.setdefault("GIT_PAGER", "cat")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        if dialect == "pwsh":
            env["NO_COLOR"] = "1"
        else:
            env["TERM"] = "dumb"
            env["BASH_SILENCE_DEPRECATION_WARNING"] = "1"

        kwargs: dict[str, Any] = {
            "cwd": resolved_cwd,
            "env": env,
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            kwargs["start_new_session"] = True

        try:
            proc = await asyncio.create_subprocess_exec(*argv, **kwargs)
        except OSError as error:
            raise HarnessError(
                f"failed to start persistent {dialect} shell: {error}",
                "SHELL_UNAVAILABLE",
                cause=error,
            ) from error

        if dialect == "pwsh" and proc.stdin is not None:
            proc.stdin.write(_PWSH_INIT_LINE.encode("utf-8"))
            await proc.stdin.drain()

        shell = _PersistentShellProcess(
            session_id=session_id,
            dialect=dialect,
            cwd=resolved_cwd,
            proc=proc,
            ansi_c=ansi_c,
        )
        self._shells[session_id] = shell
        return shell

    async def execute(
        self,
        *,
        session_id: str,
        dialect: ShellDialect,
        cwd: str,
        command: str,
        timeout_ms: int = DEFAULT_PERSISTENT_TIMEOUT_MS,
        max_output_chars: int = DEFAULT_PERSISTENT_MAX_OUTPUT_CHARS,
        signal: asyncio.Event | None = None,
    ) -> _CommandOutcome:
        """Run ``command`` in ``session_id``'s persistent shell, preserving state across calls."""
        lock = self._lock_for(session_id)
        async with lock:
            if signal is not None and signal.is_set():
                return _CommandOutcome(text="", exit_code=None, cwd=cwd)

            shell = await self._ensure_shell(session_id, dialect=dialect, cwd=cwd)
            nonce = uuid.uuid4().hex
            tag = "PWSH" if dialect == "pwsh" else "BASH"
            start_marker = f"__DSH_PERSISTENT_{tag}_START_{nonce}__"
            end_marker = f"__DSH_PERSISTENT_{tag}_END_{nonce}:"
            wrapped = _wrap_command(
                dialect,
                command,
                start_marker,
                end_marker,
                ansi_c=shell.ansi_c,
            )

            assert shell.proc.stdin is not None and shell.proc.stdout is not None
            try:
                shell.proc.stdin.write(wrapped.encode("utf-8"))
                await shell.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError):
                await self.close_session(session_id)
                # Retry once on a freshly respawned shell if the previous pipe died before write.
                shell = await self._ensure_shell(session_id, dialect=dialect, cwd=cwd)
                assert shell.proc.stdin is not None and shell.proc.stdout is not None
                shell.proc.stdin.write(wrapped.encode("utf-8"))
                await shell.proc.stdin.drain()

            end_pattern = re.compile(re.escape(end_marker) + r"(\d+)\s*\r?\n")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + (timeout_ms / 1000.0)
            buf = ""
            dropped_prefix = False
            abort_task: asyncio.Task[bool] | None = (
                asyncio.create_task(signal.wait()) if signal is not None else None
            )

            try:
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        partial = self._extract_partial(buf, start_marker, end_marker)
                        await self.close_session(session_id)
                        rendered = _trim_output(
                            partial,
                            dialect,
                            max_output_chars,
                            incomplete=dropped_prefix,
                        )
                        parts = [
                            f"Your command timed out after {round(timeout_ms / 1000)} seconds or experienced an OOM error. Below is partial output:",
                            rendered if dialect == "pwsh" else _append_marker(rendered, "[Command timed out or OOM]"),
                            _reset_notice(dialect),
                        ]
                        return _CommandOutcome(text="\n".join(p for p in parts if p), exit_code=None, cwd=shell.cwd)

                    read_task = asyncio.create_task(shell.proc.stdout.read(4096))
                    waiters: set[asyncio.Task[Any]] = {read_task}
                    if abort_task is not None:
                        waiters.add(abort_task)

                    done, _ = await asyncio.wait(
                        waiters,
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )

                    if not done:
                        read_task.cancel()
                        with contextlib.suppress(BaseException):
                            await read_task
                        partial = self._extract_partial(buf, start_marker, end_marker)
                        await self.close_session(session_id)
                        rendered = _trim_output(
                            partial,
                            dialect,
                            max_output_chars,
                            incomplete=dropped_prefix,
                        )
                        parts = [
                            f"Your command timed out after {round(timeout_ms / 1000)} seconds or experienced an OOM error. Below is partial output:",
                            rendered if dialect == "pwsh" else _append_marker(rendered, "[Command timed out or OOM]"),
                            _reset_notice(dialect),
                        ]
                        return _CommandOutcome(text="\n".join(p for p in parts if p), exit_code=None, cwd=shell.cwd)

                    if abort_task is not None and abort_task in done:
                        if not read_task.done():
                            read_task.cancel()
                            with contextlib.suppress(BaseException):
                                await read_task
                        await self.close_session(session_id)
                        return _CommandOutcome(text="", exit_code=None, cwd=shell.cwd)

                    chunk = read_task.result()
                    if not chunk:
                        # Shell process exited before emitting the end marker.
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(shell.proc.wait(), timeout=2.0)
                        code = shell.proc.returncode
                        partial = self._extract_partial(buf, start_marker, end_marker)
                        await self.close_session(session_id)
                        rendered = _trim_output(
                            partial,
                            dialect,
                            max_output_chars,
                            incomplete=dropped_prefix,
                        )
                        exit_marker = f"[shell exited: code {code}]" if code is not None else "[shell exited]"
                        text = "\n".join(
                            part
                            for part in (_append_marker(rendered, exit_marker), _reset_notice(dialect))
                            if part
                        )
                        return _CommandOutcome(text=text, exit_code=code, cwd=shell.cwd)

                    buf += chunk.decode("utf-8", errors="replace")
                    if len(buf) > _MAX_BUFFER_CHARS:
                        buf = buf[-_MAX_BUFFER_CHARS:]
                        dropped_prefix = True

                    match = end_pattern.search(buf)
                    if match is not None:
                        exit_code = int(match.group(1))
                        raw_before_end = buf[: match.start()]
                        start_idx = raw_before_end.rfind(start_marker)
                        if start_idx >= 0:
                            captured = raw_before_end[start_idx + len(start_marker) :]
                            captured = re.sub(r"^\r?\n", "", captured)
                            incomplete = False
                        else:
                            captured = raw_before_end
                            incomplete = True
                        captured = re.sub(r"(?:\r?\n)+$", "", captured)
                        rendered = _render_completed(
                            captured,
                            exit_code,
                            dialect=dialect,
                            max_chars=max_output_chars,
                            incomplete=incomplete,
                        )
                        return _CommandOutcome(text=rendered, exit_code=exit_code, cwd=shell.cwd)
            except asyncio.CancelledError:
                await self.close_session(session_id)
                raise
            finally:
                if abort_task is not None and not abort_task.done():
                    abort_task.cancel()
                    with contextlib.suppress(BaseException):
                        await abort_task

    @staticmethod
    def _extract_partial(buf: str, start_marker: str, end_marker: str) -> str:
        start_idx = buf.rfind(start_marker)
        text = buf[start_idx + len(start_marker) :] if start_idx >= 0 else buf
        text = re.sub(r"^\r?\n", "", text)
        end_idx = text.rfind(end_marker)
        if end_idx >= 0:
            text = text[:end_idx]
        return re.sub(r"(?:\r?\n)+$", "", text)

    async def close_session(self, session_id: str) -> None:
        """Terminate and remove the persistent shell for ``session_id`` if any."""
        shell = self._shells.pop(session_id, None)
        if shell is not None:
            await shell.close()

    async def close_all(self) -> None:
        """Terminate every managed persistent shell across all sessions."""
        shells = list(self._shells.values())
        self._shells.clear()
        for shell in shells:
            await shell.close()


class PersistentShellTool(ToolDefinition):
    """Model-facing persistent ``pwsh`` (Windows) / ``bash`` (POSIX) tool."""

    result_card = "terminal"

    def __init__(
        self,
        manager: PersistentShellManager,
        *,
        dialect: ShellDialect | None = None,
        timeout_ms: int = DEFAULT_PERSISTENT_TIMEOUT_MS,
        max_output_chars: int = DEFAULT_PERSISTENT_MAX_OUTPUT_CHARS,
        description: str | None = None,
    ) -> None:
        chosen: ShellDialect = dialect if dialect is not None else default_minimal_shell_dialect()
        self._manager = manager
        self._dialect: ShellDialect = chosen
        self._timeout_ms = timeout_ms
        self._max_output_chars = max_output_chars
        self.timeout_ms = timeout_ms + 10_000
        self.name = "pwsh" if chosen == "pwsh" else "bash"
        self.description = (
            description
            if description is not None
            else (MINIMAL_PWSH_DESCRIPTION if chosen == "pwsh" else MINIMAL_BASH_DESCRIPTION)
        )
        cmd_desc = (
            "The PowerShell command to run. Relative path is preferred in the command."
            if chosen == "pwsh"
            else "The bash command to run. Relative path is preferred in the command."
        )
        self.parameters = {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "required": True,
                    "description": cmd_desc,
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        }

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        command = str(args.get("command") or "")
        if command.strip() == "":
            raise ToolArgsError(["command must be a non-empty string"])
        outcome = await self._manager.execute(
            session_id=exec_ctx.session_id,
            dialect=self._dialect,
            cwd=exec_ctx.cwd or str(Path.cwd()),
            command=command,
            timeout_ms=self._timeout_ms,
            max_output_chars=self._max_output_chars,
            signal=exec_ctx.signal,
        )
        return {
            "output": outcome.text,
            "exitCode": outcome.exit_code,
            "cwd": outcome.cwd,
        }

    def render(self, args: Any, value: Any) -> list[Any]:
        text = str(value.get("output") if isinstance(value, dict) else value or "")
        return [TextBlock(text=text)]

    def presentation_meta(self, args: Any, value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return {
                "card": "terminal",
                "output": str(value.get("output") or ""),
                "exitCode": value.get("exitCode"),
                "cwd": value.get("cwd"),
            }
        return {"card": "terminal", "output": str(value or ""), "exitCode": 0}

    def present_call(self, args: Any) -> GenericCallView | TerminalCallView:
        return TerminalCallView(title=str(args.get("command") or ""))

    def present_result(self, args: Any, result: ToolResult) -> GenericResultView | TerminalResultView:
        block = result.content[0] if len(result.content) == 1 else None
        if block is None or block.type != "text":
            return GenericResultView()
        if result.isError:
            return GenericResultView(content=[TextBlock(text=f"```console\n{block.text.rstrip()}\n```")])
        return TerminalResultView(output=block.text, exitCode=0)
