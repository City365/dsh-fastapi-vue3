"""Persistent interactive PTY/piped terminal session manager.

Counterpart of ``packages/terminal/terminal`` and
``packages/api/terminal-controller``:
- Manages long-lived interactive shell sessions scoped to a DSH ``session_id``.
- Uses ``pywinpty`` when available on Windows, stdlib ``pty`` on POSIX, and
  falls back cleanly to an interactive ``asyncio.create_subprocess_exec`` shell
  with piped stdin and merged stdout/stderr.
- Maintains a 64 KiB output ring buffer per terminal so reconnecting WebSocket
  clients replay recent output immediately.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import shutil
import struct
import sys
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from dsh.contracts import HarnessError

__all__ = [
    "DEFAULT_COLS",
    "DEFAULT_HISTORY_LIMIT_BYTES",
    "DEFAULT_ROWS",
    "TerminalManager",
    "TerminalSession",
]

logger = logging.getLogger("dsh.terminal")

DEFAULT_COLS = 100
DEFAULT_ROWS = 30
DEFAULT_HISTORY_LIMIT_BYTES = 65_536
"""Ring-buffer byte ceiling (64 KiB) retained per terminal for reconnect replay."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_shell(shell: str | None) -> str:
    """Resolve the requested or platform-default shell executable path."""
    if shell is not None and shell.strip():
        candidate = shell.strip()
        found = shutil.which(candidate)
        if found:
            return found
        if Path(candidate).is_file():
            return str(Path(candidate).resolve())
        raise HarnessError(f'shell "{candidate}" was not found', "SHELL_NOT_FOUND")

    if sys.platform == "win32":
        for name in ("pwsh.exe", "powershell.exe", "cmd.exe"):
            found = shutil.which(name)
            if found:
                return found
        raise HarnessError("no supported Windows shell found on PATH", "SHELL_NOT_FOUND")

    env_shell = os.environ.get("SHELL")
    for candidate in (env_shell, "/bin/bash", "/bin/sh", "bash", "sh"):
        if not candidate:
            continue
        found = shutil.which(candidate)
        if found:
            return found
        if Path(candidate).is_file():
            return candidate
    raise HarnessError("no supported POSIX shell found", "SHELL_NOT_FOUND")


def _build_shell_argv(executable: str, *, pipe_mode: bool) -> list[str]:
    """Construct shell invocation arguments suitable for PTY or pipe mode."""
    base = Path(executable).name.lower()
    if base in ("pwsh.exe", "pwsh", "powershell.exe", "powershell"):
        if pipe_mode:
            return [executable, "-NoLogo", "-NoExit", "-Command", "-"]
        return [executable, "-NoLogo", "-NoExit"]
    if base in ("cmd.exe", "cmd"):
        return [executable]
    return [executable]


def _clamp_dimensions(cols: int, rows: int) -> tuple[int, int]:
    return (max(10, min(500, int(cols))), max(5, min(200, int(rows))))


class TerminalSession:
    """One persistent interactive terminal attached to a DSH session."""

    def __init__(
        self,
        *,
        terminal_id: str,
        session_id: str,
        cwd: str,
        shell: str,
        cols: int,
        rows: int,
        history_limit_bytes: int = DEFAULT_HISTORY_LIMIT_BYTES,
    ) -> None:
        self.id = terminal_id
        self.session_id = session_id
        self.cwd = cwd
        self.shell = shell
        self.cols = cols
        self.rows = rows
        self.created_at = _utc_now()
        self.backend: str = "pipe"
        self.alive: bool = False
        self.exit_code: int | None = None

        self._history_limit = max(1024, int(history_limit_bytes))
        self._history: deque[tuple[str, int]] = deque()
        self._history_bytes = 0
        self._subscribers: list[Callable[[str], Any]] = []
        self._exit_subscribers: list[Callable[[int | None], Any]] = []
        self._reader_task: asyncio.Task[None] | None = None
        self._closed = False

        # Backend handles (exactly one backend is active after start()).
        self._winpty_proc: Any | None = None
        self._pty_master_fd: int | None = None
        self._proc: asyncio.subprocess.Process | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize terminal metadata for REST responses."""
        return {
            "id": self.id,
            "sessionId": self.session_id,
            "cwd": self.cwd,
            "shell": self.shell,
            "cols": self.cols,
            "rows": self.rows,
            "createdAt": self.created_at,
            "alive": self.alive,
            "exitCode": self.exit_code,
            "backend": self.backend,
        }

    def history(self) -> str:
        """Return buffered terminal output (up to 64 KiB) for reconnect replay."""
        return "".join(chunk for chunk, _ in self._history)

    def subscribe(self, callback: Callable[[str], Any]) -> Callable[[], None]:
        """Register an output subscriber (sync or async callable).

        :param callback: invoked with each decoded output text chunk.
        :returns: an idempotent unsubscribe callable.
        """
        self._subscribers.append(callback)
        active = True

        def unsubscribe() -> None:
            nonlocal active
            if not active:
                return
            active = False
            with contextlib.suppress(ValueError):
                self._subscribers.remove(callback)

        return unsubscribe

    def subscribe_exit(self, callback: Callable[[int | None], Any]) -> Callable[[], None]:
        """Register a listener invoked when the underlying shell exits."""
        self._exit_subscribers.append(callback)
        active = True

        def unsubscribe() -> None:
            nonlocal active
            if not active:
                return
            active = False
            with contextlib.suppress(ValueError):
                self._exit_subscribers.remove(callback)

        return unsubscribe

    def _append_history(self, chunk: str) -> None:
        if not chunk:
            return
        encoded = chunk.encode("utf-8", errors="replace")
        size = len(encoded)
        if size >= self._history_limit:
            trimmed = encoded[-self._history_limit :].decode("utf-8", errors="ignore")
            self._history.clear()
            self._history.append((trimmed, len(trimmed.encode("utf-8"))))
            self._history_bytes = self._history[0][1]
            return
        self._history.append((chunk, size))
        self._history_bytes += size
        while self._history_bytes > self._history_limit and self._history:
            _, popped_size = self._history.popleft()
            self._history_bytes -= popped_size

    async def _emit_output(self, chunk: str) -> None:
        if not chunk:
            return
        self._append_history(chunk)
        for callback in list(self._subscribers):
            try:
                result = callback(chunk)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - isolate subscriber failures
                logger.exception("terminal output subscriber failed for %s", self.id)

    async def _emit_exit(self, exit_code: int | None) -> None:
        self.alive = False
        self.exit_code = exit_code
        for callback in list(self._exit_subscribers):
            try:
                result = callback(exit_code)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - isolate subscriber failures
                logger.exception("terminal exit subscriber failed for %s", self.id)

    async def start(self) -> None:
        """Spawn the shell using the best available backend on this platform."""
        if sys.platform == "win32":
            if await self._try_start_winpty():
                return
        elif os.name == "posix":
            if await self._try_start_posix_pty():
                return
        await self._start_pipe()

    async def _try_start_winpty(self) -> bool:
        try:
            from winpty import PtyProcess  # type: ignore[import-not-found]
        except ImportError:
            return False

        argv = _build_shell_argv(self.shell, pipe_mode=False)
        env = dict(os.environ)
        env.setdefault("TERM", "xterm-256color")
        try:
            proc = PtyProcess.spawn(argv, cwd=self.cwd, env=env, dimensions=(self.rows, self.cols))
        except Exception as error:  # noqa: BLE001 - fall back to pipe backend
            logger.warning("pywinpty spawn failed (%s); falling back to pipe shell", error)
            return False

        self._winpty_proc = proc
        self.backend = "winpty"
        self.alive = True
        self._reader_task = asyncio.create_task(self._read_winpty_loop(), name=f"dsh-term-{self.id}")
        return True

    async def _read_winpty_loop(self) -> None:
        loop = asyncio.get_running_loop()
        proc = self._winpty_proc
        exit_code: int | None = None
        try:
            while proc is not None and not self._closed:
                try:
                    chunk = await loop.run_in_executor(None, proc.read, 4096)
                except EOFError:
                    break
                except OSError:
                    break
                if not chunk:
                    if not proc.isalive():
                        break
                    await asyncio.sleep(0.01)
                    continue
                if isinstance(chunk, bytes):
                    text = chunk.decode("utf-8", errors="replace")
                else:
                    text = str(chunk)
                await self._emit_output(text)
        except asyncio.CancelledError:
            raise
        finally:
            if proc is not None:
                exit_code = getattr(proc, "exitstatus", None)
            await self._emit_exit(exit_code)

    async def _try_start_posix_pty(self) -> bool:
        try:
            import fcntl
            import pty
            import termios
        except ImportError:
            return False

        try:
            master_fd, slave_fd = pty.openpty()
        except OSError as error:
            logger.warning("pty.openpty failed (%s); falling back to pipe shell", error)
            return False

        try:
            winsize = struct.pack("HHHH", self.rows, self.cols, 0, 0)
            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
        except OSError:
            pass

        argv = _build_shell_argv(self.shell, pipe_mode=False)
        env = dict(os.environ)
        env.setdefault("TERM", "xterm-256color")
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=self.cwd,
                env=env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
            )
        except OSError as error:
            with contextlib.suppress(OSError):
                os.close(master_fd)
            with contextlib.suppress(OSError):
                os.close(slave_fd)
            logger.warning("posix pty spawn failed (%s); falling back to pipe shell", error)
            return False
        finally:
            with contextlib.suppress(OSError):
                os.close(slave_fd)

        self._pty_master_fd = master_fd
        self._proc = proc
        self.backend = "pty"
        self.alive = True
        self._reader_task = asyncio.create_task(self._read_posix_pty_loop(), name=f"dsh-term-{self.id}")
        return True

    async def _read_posix_pty_loop(self) -> None:
        loop = asyncio.get_running_loop()
        fd = self._pty_master_fd
        exit_code: int | None = None
        try:
            while fd is not None and not self._closed:
                try:
                    raw = await loop.run_in_executor(None, os.read, fd, 4096)
                except OSError:
                    break
                if not raw:
                    break
                await self._emit_output(raw.decode("utf-8", errors="replace"))
        except asyncio.CancelledError:
            raise
        finally:
            if self._proc is not None:
                with contextlib.suppress(Exception):
                    if self._proc.returncode is None:
                        await asyncio.wait_for(self._proc.wait(), timeout=1.0)
                    exit_code = self._proc.returncode
            await self._emit_exit(exit_code)

    async def _start_pipe(self) -> None:
        argv = _build_shell_argv(self.shell, pipe_mode=True)
        env = dict(os.environ)
        env.setdefault("TERM", "xterm-256color")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=self.cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except OSError as error:
            raise HarnessError(
                f'failed to spawn shell "{self.shell}": {error}',
                "TERMINAL_SPAWN_FAILED",
                cause=error,
            ) from error

        self._proc = proc
        self.backend = "pipe"
        self.alive = True
        self._reader_task = asyncio.create_task(self._read_pipe_loop(), name=f"dsh-term-{self.id}")

    async def _read_pipe_loop(self) -> None:
        proc = self._proc
        exit_code: int | None = None
        try:
            assert proc is not None and proc.stdout is not None
            while not self._closed:
                raw = await proc.stdout.read(4096)
                if not raw:
                    break
                await self._emit_output(raw.decode("utf-8", errors="replace"))
        except asyncio.CancelledError:
            raise
        finally:
            if proc is not None:
                with contextlib.suppress(Exception):
                    if proc.returncode is None:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    exit_code = proc.returncode
            await self._emit_exit(exit_code)

    async def write(self, data: str) -> None:
        """Send input characters to the running shell."""
        if self._closed or not self.alive:
            raise HarnessError(f'terminal "{self.id}" is closed', "TERMINAL_CLOSED")
        if not data:
            return

        if self.backend == "winpty" and self._winpty_proc is not None:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self._winpty_proc.write, data)
            return

        if self.backend == "pty" and self._pty_master_fd is not None:
            encoded = data.encode("utf-8", errors="replace")
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, os.write, self._pty_master_fd, encoded)
            return

        if self._proc is not None and self._proc.stdin is not None:
            # Pipe-backed shells expect newline-terminated commands; xterm sends '\r' on Enter.
            normalized = data.replace("\r\n", "\n").replace("\r", "\n")
            self._proc.stdin.write(normalized.encode("utf-8", errors="replace"))
            await self._proc.stdin.drain()
            return

        raise HarnessError(f'terminal "{self.id}" stdin is unavailable', "TERMINAL_CLOSED")

    async def resize(self, cols: int, rows: int) -> None:
        """Resize the terminal viewport dimensions."""
        new_cols, new_rows = _clamp_dimensions(cols, rows)
        self.cols = new_cols
        self.rows = new_rows

        if self.backend == "winpty" and self._winpty_proc is not None:
            with contextlib.suppress(Exception):
                self._winpty_proc.setwinsize(new_rows, new_cols)
            return

        if self.backend == "pty" and self._pty_master_fd is not None:
            with contextlib.suppress(Exception):
                import fcntl
                import termios

                winsize = struct.pack("HHHH", new_rows, new_cols, 0, 0)
                fcntl.ioctl(self._pty_master_fd, termios.TIOCSWINSZ, winsize)

    async def close(self) -> None:
        """Terminate the shell process and release backend resources cleanly."""
        if self._closed:
            return
        self._closed = True
        self.alive = False

        if self._winpty_proc is not None:
            with contextlib.suppress(Exception):
                self._winpty_proc.close(force=True)
            self._winpty_proc = None

        if self._pty_master_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._pty_master_fd)
            self._pty_master_fd = None

        if self._proc is not None:
            proc = self._proc
            self._proc = None
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                except RuntimeError:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        proc.kill()
            self.exit_code = proc.returncode

        task = self._reader_task
        self._reader_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task

        self._subscribers.clear()
        self._exit_subscribers.clear()


class TerminalManager:
    """Registry and lifecycle manager for per-session interactive terminals."""

    def __init__(self, *, history_limit_bytes: int = DEFAULT_HISTORY_LIMIT_BYTES) -> None:
        self._history_limit_bytes = history_limit_bytes
        self._sessions: dict[str, dict[str, TerminalSession]] = {}

    async def create(
        self,
        session_id: str,
        cwd: str,
        shell: str | None = None,
        cols: int = DEFAULT_COLS,
        rows: int = DEFAULT_ROWS,
    ) -> TerminalSession:
        """Spawn and register a new persistent terminal for ``session_id``.

        :param session_id: owning session identifier.
        :param cwd: existing working directory to start the shell in.
        :param shell: optional shell name or executable path.
        :param cols: initial terminal columns.
        :param rows: initial terminal rows.
        :returns: the live :class:`TerminalSession`.
        :raises HarnessError: ``FS_NOT_FOUND``, ``FS_NOT_DIRECTORY``, ``SHELL_NOT_FOUND``,
            or ``TERMINAL_SPAWN_FAILED``.
        """
        candidate_cwd = Path(cwd).expanduser()
        try:
            resolved_cwd = candidate_cwd.resolve(strict=True)
        except OSError as error:
            raise HarnessError(
                f'terminal cwd "{cwd}" does not exist',
                "FS_NOT_FOUND",
                cause=error,
            ) from error
        if not resolved_cwd.is_dir():
            raise HarnessError(f'terminal cwd "{resolved_cwd}" is not a directory', "FS_NOT_DIRECTORY")

        resolved_shell = _resolve_shell(shell)
        clamped_cols, clamped_rows = _clamp_dimensions(cols, rows)
        terminal_id = f"term_{uuid.uuid4().hex[:12]}"

        term = TerminalSession(
            terminal_id=terminal_id,
            session_id=session_id,
            cwd=str(resolved_cwd),
            shell=resolved_shell,
            cols=clamped_cols,
            rows=clamped_rows,
            history_limit_bytes=self._history_limit_bytes,
        )
        await term.start()
        self._sessions.setdefault(session_id, {})[terminal_id] = term
        return term

    def list(self, session_id: str) -> list[TerminalSession]:
        """List all terminals registered under ``session_id``."""
        return list(self._sessions.get(session_id, {}).values())

    def get(self, session_id: str, terminal_id: str) -> TerminalSession:
        """Return one terminal or raise ``TERMINAL_NOT_FOUND``."""
        term = self._sessions.get(session_id, {}).get(terminal_id)
        if term is None:
            raise HarnessError(
                f'terminal "{terminal_id}" not found for session "{session_id}"',
                "TERMINAL_NOT_FOUND",
                details={"sessionId": session_id, "terminalId": terminal_id},
            )
        return term

    async def write(self, session_id: str, terminal_id: str, data: str) -> None:
        """Write input data to one terminal."""
        term = self.get(session_id, terminal_id)
        await term.write(data)

    async def resize(self, session_id: str, terminal_id: str, cols: int, rows: int) -> None:
        """Resize one terminal."""
        term = self.get(session_id, terminal_id)
        await term.resize(cols, rows)

    async def close(self, session_id: str, terminal_id: str) -> None:
        """Close and remove one terminal."""
        bucket = self._sessions.get(session_id)
        if bucket is None or terminal_id not in bucket:
            raise HarnessError(
                f'terminal "{terminal_id}" not found for session "{session_id}"',
                "TERMINAL_NOT_FOUND",
                details={"sessionId": session_id, "terminalId": terminal_id},
            )
        term = bucket.pop(terminal_id)
        if not bucket:
            self._sessions.pop(session_id, None)
        await term.close()

    async def close_session(self, session_id: str) -> None:
        """Close all terminals belonging to ``session_id``."""
        bucket = self._sessions.pop(session_id, None)
        if not bucket:
            return
        for term in list(bucket.values()):
            await term.close()

    async def close_all(self) -> None:
        """Close every terminal across all sessions."""
        buckets = list(self._sessions.values())
        self._sessions.clear()
        for bucket in buckets:
            for term in list(bucket.values()):
                await term.close()
