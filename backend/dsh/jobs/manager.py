"""Background job management and model-facing job tools.

1:1 port of ``packages/jobs``: spawns async background shell subprocesses,
captures stdout/stderr into bounded ring buffers, supports paginated output
reads, tree-safe termination on Windows and POSIX, and exposes ``job_list``,
``job_output``, and ``job_stop`` tools.
"""

from __future__ import annotations

import asyncio
import collections
import os
import signal
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from dsh.contracts import HarnessError, ToolDefinition, ToolRunContext

__all__ = [
    "JobListTool",
    "JobManager",
    "JobOutputTool",
    "JobRecord",
    "JobStatus",
    "JobStopTool",
]

JobStatus = Literal["running", "completed", "failed", "stopped"]

DEFAULT_RING_BUFFER_LINES = 2000


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class JobRecord:
    """Metadata and lifecycle state for one background job."""

    id: str
    sessionId: str
    command: str
    cwd: str
    status: JobStatus = "running"
    pid: int | None = None
    exitCode: int | None = None
    startedAt: int = field(default_factory=_now_ms)
    endedAt: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this record into a camelCase JSON mapping."""
        return {
            "id": self.id,
            "sessionId": self.sessionId,
            "command": self.command,
            "cwd": self.cwd,
            "status": self.status,
            "pid": self.pid,
            "exitCode": self.exitCode,
            "startedAt": self.startedAt,
            "endedAt": self.endedAt,
        }


class _ManagedJob:
    """Internal runtime bundle holding the subprocess, ring buffer, and tasks."""

    def __init__(
        self,
        record: JobRecord,
        process: asyncio.subprocess.Process,
        max_lines: int,
    ) -> None:
        self.record = record
        self.process = process
        self.buffer: collections.deque[str] = collections.deque(maxlen=max_lines)
        self.max_lines = max_lines
        self.total_lines = 0
        self.tasks: list[asyncio.Task[Any]] = []
        self.done = asyncio.Event()

    def append_line(self, line: str) -> None:
        self.buffer.append(line)
        self.total_lines += 1

    def slice_output(self, offset: int = 0, limit: int = 200) -> dict[str, Any]:
        safe_offset = max(0, offset)
        safe_limit = max(1, min(limit, self.max_lines))
        retained_start = max(0, self.total_lines - len(self.buffer))
        effective_start = max(safe_offset, retained_start)
        rel_start = effective_start - retained_start
        items = list(self.buffer)[rel_start : rel_start + safe_limit]
        return {
            "jobId": self.record.id,
            "status": self.record.status,
            "exitCode": self.record.exitCode,
            "offset": effective_start,
            "totalLines": self.total_lines,
            "droppedLines": retained_start,
            "lines": items,
            "text": "\n".join(items),
            "truncated": (effective_start + len(items)) < self.total_lines,
        }


async def _terminate_process_tree(process: asyncio.subprocess.Process) -> None:
    """Terminate ``process`` and its descendants across Windows and POSIX."""
    if process.returncode is not None:
        return
    pid = process.pid
    if pid is None:
        return

    if sys.platform == "win32":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(pid),
                "/T",
                "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=5.0)
        except Exception:
            try:
                process.kill()
            except ProcessLookupError:
                pass
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(process.wait(), timeout=2.0)
            return
        except asyncio.TimeoutError:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    process.kill()
                except ProcessLookupError:
                    pass

    try:
        await asyncio.wait_for(process.wait(), timeout=3.0)
    except asyncio.TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass


class JobManager:
    """Manages session-scoped async background shell jobs."""

    def __init__(self, *, max_buffer_lines: int = DEFAULT_RING_BUFFER_LINES) -> None:
        self._max_buffer_lines = max(16, max_buffer_lines)
        self._jobs: dict[str, dict[str, _ManagedJob]] = {}

    async def start(
        self,
        session_id: str,
        command: str,
        cwd: str | None = None,
    ) -> JobRecord:
        """Spawn a background shell job attached to ``session_id``."""
        if not command or not command.strip():
            raise HarnessError("command must be a non-empty string", "INVALID_REQUEST")

        resolved_cwd = str(Path(cwd).resolve()) if cwd else str(Path.cwd())
        if not os.path.isdir(resolved_cwd):
            raise HarnessError(f'working directory "{resolved_cwd}" does not exist', "INVALID_REQUEST")

        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": resolved_cwd,
        }
        if sys.platform != "win32":
            kwargs["start_new_session"] = True

        process = await asyncio.create_subprocess_shell(command, **kwargs)
        job_id = f"job_{uuid.uuid4().hex[:10]}"
        record = JobRecord(
            id=job_id,
            sessionId=session_id,
            command=command,
            cwd=resolved_cwd,
            status="running",
            pid=process.pid,
            startedAt=_now_ms(),
        )
        managed = _ManagedJob(record, process, self._max_buffer_lines)
        self._jobs.setdefault(session_id, {})[job_id] = managed

        async def _pump(stream: asyncio.StreamReader | None, prefix: str = "") -> None:
            if stream is None:
                return
            try:
                while True:
                    raw = await stream.readline()
                    if not raw:
                        break
                    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    managed.append_line(f"{prefix}{text}" if prefix else text)
            except asyncio.CancelledError:
                return

        async def _waiter() -> None:
            try:
                exit_code = await process.wait()
                # Drain stream readers before marking the job done.
                await asyncio.gather(*reader_tasks, return_exceptions=True)
                record.exitCode = exit_code
                record.endedAt = record.endedAt or _now_ms()
                if record.status == "running":
                    record.status = "completed" if exit_code == 0 else "failed"
            except asyncio.CancelledError:
                return
            finally:
                managed.done.set()

        reader_tasks = [
            asyncio.create_task(_pump(process.stdout)),
            asyncio.create_task(_pump(process.stderr, "[stderr] ")),
        ]
        wait_task = asyncio.create_task(_waiter())
        managed.tasks = [*reader_tasks, wait_task]
        return record

    def _resolve(self, session_id: str, job_id: str) -> _ManagedJob:
        session_jobs = self._jobs.get(session_id)
        if not session_jobs or job_id not in session_jobs:
            raise HarnessError(f'job "{job_id}" not found', "JOB_NOT_FOUND")
        return session_jobs[job_id]

    def get(self, session_id: str, job_id: str) -> JobRecord:
        """Return metadata for one job."""
        return self._resolve(session_id, job_id).record

    def list(self, session_id: str) -> list[JobRecord]:
        """List jobs for ``session_id`` ordered by start time."""
        session_jobs = self._jobs.get(session_id, {})
        records = [managed.record for managed in session_jobs.values()]
        records.sort(key=lambda item: item.startedAt)
        return records

    def output(
        self,
        session_id: str,
        job_id: str,
        *,
        offset: int = 0,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Return a bounded slice of captured stdout/stderr lines."""
        managed = self._resolve(session_id, job_id)
        return managed.slice_output(offset=offset, limit=limit)

    async def wait(self, session_id: str, job_id: str, *, timeout: float | None = None) -> JobRecord:
        """Await job completion (primarily useful in tests and coordination)."""
        managed = self._resolve(session_id, job_id)
        await asyncio.wait_for(managed.done.wait(), timeout=timeout)
        return managed.record

    async def stop(self, session_id: str, job_id: str) -> JobRecord:
        """Terminate a running job and its child process tree."""
        managed = self._resolve(session_id, job_id)
        record = managed.record
        if record.status == "running":
            record.status = "stopped"
            record.endedAt = _now_ms()
            await _terminate_process_tree(managed.process)
            record.exitCode = managed.process.returncode
            for task in managed.tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*managed.tasks, return_exceptions=True)
            managed.done.set()
        return record

    async def close_all(self) -> None:
        """Stop every running job across all sessions."""
        stop_coros = []
        for session_id, jobs in list(self._jobs.items()):
            for job_id, managed in list(jobs.items()):
                if managed.record.status == "running":
                    stop_coros.append(self.stop(session_id, job_id))
                else:
                    for task in managed.tasks:
                        if not task.done():
                            task.cancel()
        if stop_coros:
            await asyncio.gather(*stop_coros, return_exceptions=True)


# ---------------------------------------------------------------------------
# Model-facing tools
# ---------------------------------------------------------------------------


class JobListTool(ToolDefinition):
    """List background jobs associated with the current session."""

    name = "job_list"
    description = "List all background jobs started in the current session."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {},
    }

    def __init__(self, manager: JobManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        jobs = self._manager.list(exec_ctx.session_id)
        return {"jobs": [job.to_dict() for job in jobs]}

    def is_concurrency_safe(self, args: Any) -> bool:
        return True


class JobOutputTool(ToolDefinition):
    """Read captured stdout/stderr output from a background job."""

    name = "job_output"
    description = "Read captured stdout/stderr lines from a background job."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "jobId": {"type": "string", "description": "Identifier of the background job."},
            "offset": {"type": "integer", "minimum": 0, "description": "Zero-based starting line index."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "Maximum lines to return."},
        },
        "required": ["jobId"],
    }

    def __init__(self, manager: JobManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        job_id = str(payload.get("jobId") or "")
        offset = int(payload.get("offset", 0))
        limit = int(payload.get("limit", 200))
        return self._manager.output(exec_ctx.session_id, job_id, offset=offset, limit=limit)

    def is_concurrency_safe(self, args: Any) -> bool:
        return True


class JobStopTool(ToolDefinition):
    """Stop a running background job."""

    name = "job_stop"
    description = "Terminate a running background job and its subprocess tree."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "jobId": {"type": "string", "description": "Identifier of the background job to stop."},
        },
        "required": ["jobId"],
    }

    def __init__(self, manager: JobManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        job_id = str(payload.get("jobId") or "")
        record = await self._manager.stop(exec_ctx.session_id, job_id)
        return {"job": record.to_dict()}
