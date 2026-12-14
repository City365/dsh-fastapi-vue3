"""Background job management and model-facing job tools.

Adapted from ``packages/jobs``: spawns async background shell subprocesses,
captures stdout/stderr into bounded ring buffers, supports paginated output
reads, tree-safe termination on Windows and POSIX, and exposes ``job_list``,
``job_output``, and ``job_stop`` tools.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import os
import shutil
import signal
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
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

JobStatus = Literal["running", "completed", "failed", "stopped", "interrupted"]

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
    kind: str = "command"
    historical: bool = False
    detail: str | None = None
    toolCall: dict[str, str] | None = None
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
            "kind": self.kind,
            "historical": self.historical,
            "detail": self.detail,
            "toolCall": self.toolCall,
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
        max_lines: int,
    ) -> None:
        self.record = record
        self.buffer: collections.deque[str] = collections.deque(maxlen=max_lines)
        self.max_lines = max_lines
        self.total_lines = 0
        self.cursor = 0
        self.stopping = False
        self.waiters = 0
        self.task: asyncio.Task[None] | None = None
        self.done = asyncio.Event()

    def append_line(self, line: str) -> None:
        for offset in range(0, max(1, len(line)), 16384):
            self.buffer.append(line[offset:offset + 16384])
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
    """Own running producers and combine their state with durable session history."""

    def __init__(self, *, max_buffer_lines: int = DEFAULT_RING_BUFFER_LINES) -> None:
        self._max_buffer_lines = max(16, max_buffer_lines)
        self._jobs: dict[str, dict[str, _ManagedJob]] = {}

    session: Callable[[str], Any] | None = None
    notify: Callable[[JobRecord, str], None] | None = None
    closing = False
    steered: Callable[[str], bool] | None = None

    def _publish(self, record: JobRecord, *, cause: str | None = None, reported: bool = False) -> None:
        if self.session is None:
            return
        data = {"jobId": record.id, "owner": record.sessionId, "kind": record.kind,
                "label": record.command, "startedAt": record.startedAt}
        if record.toolCall:
            data["toolCall"] = record.toolCall
        if record.detail:
            data["detail"] = record.detail
        if cause:
            data.update(status="killed" if record.status == "stopped" else record.status,
                        cause=cause, finishedAt=record.endedAt, producerReported=reported)
        self.session(record.sessionId).append("job/settled" if cause else "job/registered", data, ignorable=True)

    def submit(self, sid: str, label: str, cwd: str, kind: str,
               work: Callable[[Callable[[str], None]], Awaitable[int]], *, notify: bool = True,
               context: ToolRunContext | None = None) -> JobRecord:
        if self.closing:
            raise HarnessError("Job manager is closing", "INVALID_REQUEST")
        if sum(not job.done.is_set() for job in self._jobs.get(sid, {}).values()) >= 10:
            raise HarnessError("每个会话最多同时执行 10 个后台任务", "JOB_CAPACITY_EXCEEDED")
        record = JobRecord(f"job_{uuid.uuid4().hex}", sid, label, cwd, kind=kind)
        if context and context.call_id:
            record.toolCall = {"callId": context.call_id, "rootCallId": context.root_call_id or context.call_id}
        managed = _ManagedJob(record, self._max_buffer_lines)
        self._publish(record)
        self._jobs.setdefault(sid, {})[record.id] = managed

        def finish() -> None:
            if managed.done.is_set():
                return
            record.endedAt = _now_ms()
            cause = "teardown" if self.closing else "kill" if managed.stopping else "producer"
            if managed.stopping or record.status == "running":
                record.status = "stopped"
            try:
                self._publish(record, cause=cause, reported=record.exitCode is not None)
                if notify and cause == "producer" and self.notify and not managed.waiters:
                    self.notify(record, "\n".join(managed.buffer)[-1500:])
            except Exception:
                logging.getLogger(__name__).exception("Failed to publish job settlement %s", record.id)
            finally:
                managed.done.set()

        async def run() -> None:
            try:
                record.exitCode = await work(managed.append_line)
                record.status = "completed" if record.exitCode == 0 else "failed"
            except asyncio.CancelledError:
                record.status = "stopped"
            except Exception as exc:
                record.detail = str(exc)[:1000]
                managed.append_line(record.detail)
                record.status = "failed"
            finally:
                finish()

        task = asyncio.create_task(run(), name=record.id)
        task.add_done_callback(lambda _: finish())  # Cancelled before entering run().
        managed.task = task
        return record

    async def start(self, session_id: str, command: str, cwd: str | None = None) -> JobRecord:
        """Run an explicit local command. Model tools use their sandboxed executor instead."""
        folder = Path(cwd or ".").resolve()
        if not command.strip() or not folder.is_dir():
            raise HarnessError("Invalid command or working directory", "INVALID_REQUEST")
        if sys.platform == "win32":
            git = shutil.which("git")
            bash = next((p / "bin/bash.exe" for p in Path(git).parents
                         if (p / "cmd/git.exe").is_file() and (p / "bin/bash.exe").is_file()), None) if git else None
            if not bash or not bash.is_file():
                raise HarnessError("Git Bash unavailable", "INVALID_REQUEST")
            argv = (str(bash), "--noprofile", "--norc", "-c", command)
        else:
            argv = ("/bin/sh", "-c", command)

        async def execute(emit: Callable[[str], None]) -> int:
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                *argv, cwd=folder, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=sys.platform != "win32"))
            try:
                proc = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                await _terminate_process_tree(await spawn)
                raise
            record.pid = proc.pid

            async def pump(stream: asyncio.StreamReader, prefix: str) -> None:
                pending = b""
                while chunk := await stream.read(8192):
                    lines = (pending + chunk).split(b"\n")
                    pending = lines.pop()
                    if len(pending) >= 16384:
                        lines.append(pending)
                        pending = b""
                    for line in lines:
                        emit(prefix + line.decode(errors="replace").rstrip("\r"))
                if pending:
                    emit(prefix + pending.decode(errors="replace"))
            try:
                await asyncio.gather(pump(proc.stdout, ""), pump(proc.stderr, "[stderr] "))
                return await proc.wait()
            finally:
                if proc.returncode is None:
                    await _terminate_process_tree(proc)

        record = self.submit(session_id, command, str(folder), "command", execute, notify=False)
        return record

    def _resolve(self, session_id: str, job_id: str) -> _ManagedJob:
        session_jobs = self._jobs.get(session_id)
        if not session_jobs or job_id not in session_jobs:
            if self.session and any(item.id == job_id for item in self.list(session_id)):
                raise HarnessError("服务已重启，历史任务仅保留执行记录", "JOB_EXPIRED")
            raise HarnessError(f'job "{job_id}" not found', "JOB_NOT_FOUND")
        return session_jobs[job_id]

    def get(self, session_id: str, job_id: str) -> JobRecord:
        """Return metadata for one job."""
        return self._resolve(session_id, job_id).record

    def list(self, session_id: str) -> list[JobRecord]:
        """List jobs for ``session_id`` ordered by start time."""
        session_jobs = self._jobs.get(session_id, {})
        records = [managed.record for managed in session_jobs.values()]
        if self.session:
            history = {}
            for event in self.session(session_id).events:
                if event.type not in ("job/registered", "job/settled"):
                    continue
                data = event.data
                jid = data.get("jobId")
                if not jid or jid in session_jobs or data.get("owner") != session_id:
                    continue
                status = data.get("status") if event.type == "job/settled" else None
                history[jid] = JobRecord(
                    jid, session_id, data.get("label", ""), "", kind=data.get("kind", "command"),
                    historical=True, detail=data.get("detail"), toolCall=data.get("toolCall"),
                    startedAt=data.get("startedAt", event.time), endedAt=data.get("finishedAt"),
                    status={"completed": "completed", "failed": "failed", "killed": "stopped"}.get(status, "interrupted"),
                )
            records.extend(history.values())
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

    async def stop(self, session_id: str, job_id: str, reason: str = "") -> JobRecord:
        """Terminate a running job and its child process tree."""
        managed = self._resolve(session_id, job_id)
        record = managed.record
        if not managed.done.is_set():
            if not managed.stopping:
                managed.stopping = True
                record.detail = reason[:1000] or None
                if managed.task is not None:
                    managed.task.cancel()
            await managed.done.wait()
        return record

    async def close_owner(self, sid: str) -> None:
        await asyncio.gather(*(self.stop(sid, jid) for jid in self._jobs.get(sid, {})))
        self._jobs.pop(sid, None)

    async def close_all(self) -> None:
        self.closing = True
        await asyncio.gather(*(self.stop(sid, jid) for sid, jobs in self._jobs.items() for jid in jobs))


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
    description = "Read unread output for job_id. Use wait=true to wait until finished, timeout or user steer."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "jobId": {"type": "string", "description": "Identifier of the background job."},
            "wait": {"type": "boolean"},
            "timeout_ms": {"type": "integer", "minimum": 1, "maximum": 3600000},
            "offset": {"type": "integer", "minimum": 0, "description": "Zero-based starting line index."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "Maximum lines to return."},
        },
        "anyOf": [{"required": ["job_id"]}, {"required": ["jobId"]}],
    }

    def __init__(self, manager: JobManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        job_id = str(payload.get("job_id") or payload.get("jobId") or "")
        managed = self._manager._resolve(exec_ctx.session_id, job_id)
        interrupted = False
        if payload.get("wait") and not managed.done.is_set():
            managed.waiters += 1
            try:
                deadline = asyncio.get_running_loop().time() + payload.get("timeout_ms", 30000) / 1000
                while not managed.done.is_set() and not exec_ctx.aborted:
                    if self._manager.steered and self._manager.steered(exec_ctx.session_id):
                        interrupted = True
                        break
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        await asyncio.wait_for(managed.done.wait(), min(0.1, remaining))
                    except TimeoutError:
                        pass
            finally:
                managed.waiters -= 1
        offset = int(payload.get("offset", managed.cursor))
        limit = int(payload.get("limit", 200))
        out = managed.slice_output(offset, limit)
        if interrupted:
            out["interruptedBy"] = "user"
        managed.cursor = max(managed.cursor, out["offset"] + len(out["lines"]))
        return out

    def is_concurrency_safe(self, args: Any) -> bool:
        return False


class JobStopTool(ToolDefinition):
    """Stop a running background job."""

    name = "job_stop"
    description = "Terminate a running background job and its subprocess tree."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "jobId": {"type": "string", "description": "Identifier of the background job to stop."},
        },
        "anyOf": [{"required": ["job_id"]}, {"required": ["jobId"]}],
    }

    def __init__(self, manager: JobManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        job_id = str(payload.get("job_id") or payload.get("jobId") or "")
        record = await self._manager.stop(exec_ctx.session_id, job_id, payload.get("reason") or "")
        return {"job": record.to_dict()}


class JobKillTool(JobStopTool):
    name = "job_kill"
    parameters = {"type": "object", "required": ["job_id"],
                  "properties": {"job_id": {"type": "string"}, "reason": {"type": "string"}}}
