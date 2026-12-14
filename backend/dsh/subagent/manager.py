"""Subagent delegation, lifecycle management, and model-facing tools.

1:1 port of ``packages/subagent``: enforces a durable delegation depth cap,
tracks parent-child agent relationships backed by canonical child v4 sessions,
supports asynchronous waiting, continuable inter-agent follow-up messages,
clean cancellation, and exposes ``invoke_subagent``, ``wait_agent``,
``send_agent_message``, and ``stop_agent`` tools.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from dsh.contracts import HarnessError, ToolDefinition, ToolRunContext

__all__ = [
    "DEFAULT_MAX_DELEGATION_DEPTH",
    "SUBAGENT_DELEGATION_CONTEXT",
    "WAIT_DEFAULT_TIMEOUT_MS",
    "WAIT_MAX_TIMEOUT_MS",
    "WAIT_MIN_TIMEOUT_MS",
    "InvokeSubagentTool",
    "SendAgentMessageTool",
    "StopAgentTool",
    "SubagentCanceller",
    "SubagentDepthResolver",
    "SubagentManager",
    "SubagentMode",
    "SubagentRecord",
    "SubagentRestorer",
    "SubagentRunner",
    "SubagentSessionPreparer",
    "SubagentSettledHook",
    "SubagentStatus",
    "WaitAgentTool",
]

SubagentStatus = Literal["running", "completed", "failed", "stopped"]
SubagentMode = Literal["spawn", "fork"]
DEFAULT_MAX_DELEGATION_DEPTH = 3

WAIT_MIN_TIMEOUT_MS = 10_000
WAIT_MAX_TIMEOUT_MS = 3_600_000
WAIT_DEFAULT_TIMEOUT_MS = 30_000

# Exact model-facing delegation context from `packages/subagent/subagent/src/child-agent.ts`.
SUBAGENT_DELEGATION_CONTEXT = (
    "You are a delegated subagent: your permission scope was fixed when you were started and cannot be "
    "widened from inside this session — operations that require approval are rejected automatically. "
    "When the task needs access beyond that scope, do not retry the denied operation; state the "
    "limitation in your reply so the delegating agent can handle it. Messages from other agents begin with "
    '"Agent <name> sent a message:". Other user messages come from the human user, who reads this conversation '
    "directly. You can still message other agents to coordinate, but answer the human user in your reply."
)

SubagentRunner = Callable[["SubagentRecord", str | None], Awaitable[str]]
SubagentSessionPreparer = Callable[["SubagentRecord"], Awaitable[str] | str]
SubagentCanceller = Callable[["SubagentRecord"], Awaitable[None] | None]
SubagentDepthResolver = Callable[[str], int]
SubagentRestorer = Callable[[str, str], "SubagentRecord | None"]
SubagentSettledHook = Callable[["SubagentRecord"], Any]


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class SubagentRecord:
    """Lifecycle and outcome record for one delegated child agent."""

    id: str
    parentSession: str
    role: str
    prompt: str
    delegationDepth: int
    sessionId: str | None = None
    mode: SubagentMode = "spawn"
    preset: str | None = None
    provider: str | None = None
    model: str | None = None
    requestedProvider: str | None = None
    requestedModel: str | None = None
    status: SubagentStatus = "running"
    result: str | None = None
    error: str | None = None
    turnCount: int = 0
    stepCount: int = 0
    totalTokens: int = 0
    inputTokens: int = 0
    outputTokens: int = 0
    cacheReadTokens: int = 0
    messages: list[dict[str, Any]] = field(default_factory=list)
    startedAt: int = field(default_factory=_now_ms)
    endedAt: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this record into a camelCase JSON mapping."""
        payload: dict[str, Any] = {
            "id": self.id,
            "sessionId": self.sessionId or self.id,
            "parentSession": self.parentSession,
            "origin": "subagent",
            "role": self.role,
            "mode": self.mode,
            "prompt": self.prompt,
            "preset": self.preset,
            "provider": self.provider,
            "model": self.model,
            "delegationDepth": self.delegationDepth,
            "status": self.status,
            "result": self.result,
            "error": self.error,
            "turnCount": self.turnCount,
            "stepCount": self.stepCount,
            "totalTokens": self.totalTokens,
            "inputTokens": self.inputTokens,
            "outputTokens": self.outputTokens,
            "cacheReadTokens": self.cacheReadTokens,
            "messages": list(self.messages),
            "startedAt": self.startedAt,
            "endedAt": self.endedAt,
        }
        return payload


async def _default_runner(record: SubagentRecord, prompt: str) -> str:
    """Fallback runner used only in isolated unit tests without an attached AgentLoop."""
    await asyncio.sleep(0)
    return f"[{record.role}] completed: {prompt}"


class _ManagedSubagent:
    """Internal handle pairing a ``SubagentRecord`` with its async task & continuation queue."""

    def __init__(self, record: SubagentRecord) -> None:
        self.record = record
        self.done = asyncio.Event()
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.task: asyncio.Task[Any] | None = None


class SubagentManager:
    """Coordinates child subagents with bounded delegation depth and continuable execution."""

    def __init__(
        self,
        *,
        max_depth: int = DEFAULT_MAX_DELEGATION_DEPTH,
        max_parallel: int | None = None,
        allow_model_choice: bool = False,
        runner: SubagentRunner | None = None,
        session_preparer: SubagentSessionPreparer | None = None,
        canceller: SubagentCanceller | None = None,
        depth_resolver: SubagentDepthResolver | None = None,
        restorer: SubagentRestorer | None = None,
        on_settled: SubagentSettledHook | None = None,
    ) -> None:
        if max_depth < 0:
            raise HarnessError("max_depth must be >= 0", "INVALID_REQUEST")
        if max_parallel is not None and max_parallel < 1:
            raise HarnessError("max_parallel must be >= 1", "INVALID_REQUEST")
        self.max_depth = max_depth
        self.max_parallel: int | None = max_parallel
        self.allow_model_choice: bool = allow_model_choice
        self._runner: SubagentRunner = runner or _default_runner
        self._has_custom_runner: bool = runner is not None
        self._session_preparer: SubagentSessionPreparer | None = session_preparer
        self._canceller: SubagentCanceller | None = canceller
        self._depth_resolver: SubagentDepthResolver | None = depth_resolver
        self._restorer: SubagentRestorer | None = restorer
        self._on_settled: SubagentSettledHook | None = on_settled
        self._by_parent: dict[str, dict[str, _ManagedSubagent]] = {}
        self._by_id: dict[str, _ManagedSubagent] = {}

    def set_runner(self, runner: SubagentRunner) -> None:
        """Replace the execution callback used for newly invoked subagents."""
        self._runner = runner
        self._has_custom_runner = True

    def configure_runtime(
        self,
        *,
        runner: SubagentRunner,
        session_preparer: SubagentSessionPreparer | None = None,
        canceller: SubagentCanceller | None = None,
        depth_resolver: SubagentDepthResolver | None = None,
        restorer: SubagentRestorer | None = None,
        on_settled: SubagentSettledHook | None = None,
    ) -> None:
        """Attach the live session-backed AgentLoop runtime hooks."""
        self._runner = runner
        self._has_custom_runner = True
        self._session_preparer = session_preparer
        self._canceller = canceller
        self._depth_resolver = depth_resolver
        self._restorer = restorer
        self._on_settled = on_settled

    def _depth_for_session(self, session_id: str, explicit_depth: int | None) -> int:
        if explicit_depth is not None:
            return explicit_depth
        existing = self._by_id.get(session_id)
        if existing is not None:
            return existing.record.delegationDepth
        if self._depth_resolver is not None:
            try:
                resolved = int(self._depth_resolver(session_id))
                if resolved >= 0:
                    return resolved
            except Exception:  # noqa: BLE001 - fall back to depth 0 if session is transient
                pass
        return 0

    def _launch_driver(self, managed: _ManagedSubagent, initial_prompt: str | None) -> None:
        """Drive one turn and any queued follow-up messages until the inbox drains."""
        record = managed.record
        managed.done.clear()

        async def _run() -> None:
            next_prompt: str | None = initial_prompt
            try:
                while True:
                    summary = await self._runner(record, next_prompt)
                    if record.status != "running":
                        break
                    record.result = summary
                    # Drain any follow-up inter-agent messages queued while this turn was running.
                    if self._has_custom_runner and not managed.inbox.empty():
                        queued = managed.inbox.get_nowait()
                        sender = str(queued.get("sender") or "parent")
                        body = str(queued.get("content") or "")
                        next_prompt = f"Agent {sender} sent a message:\n{body}"
                        continue
                    break
                if record.status == "running":
                    record.status = "completed"
                    record.endedAt = _now_ms()
            except asyncio.CancelledError:
                if record.status == "running":
                    record.status = "stopped"
                    record.endedAt = _now_ms()
                raise
            except Exception as exc:  # noqa: BLE001 - subagent failure must record cleanly
                if record.status == "running":
                    record.status = "failed"
                    record.error = str(exc)
                    record.endedAt = _now_ms()
            finally:
                managed.done.set()
                if self._on_settled is not None and record.status != "running":
                    try:
                        res = self._on_settled(record)
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception:  # noqa: BLE001 - settlement notice never breaks child teardown
                        pass

        managed.task = asyncio.create_task(_run())

    root_resolver: Callable[[str], str] | None = None

    def running_for_root(self, sid: str) -> int:
        return self._running_count_for_root(self._root_session_for(sid))

    def check_resume(self, parent: str, child: str) -> None:
        managed = self._resolve(parent, child)
        if managed.task is not None and not managed.task.done():
            return
        if self.max_parallel is not None and self.running_for_root(parent) >= self.max_parallel:
            raise HarnessError("子智能体并行数量已达上限", "SUBAGENT_CAPACITY_EXCEEDED")

    def _root_session_for(self, session_id: str) -> str:
        """Walk known parent links up to the root session owning this delegation tree."""
        if self.root_resolver:
            return self.root_resolver(session_id)
        current = session_id
        seen: set[str] = {current}
        while current in self._by_id:
            parent = self._by_id[current].record.parentSession
            if not parent or parent in seen:
                break
            seen.add(parent)
            current = parent
        return current

    def _running_count_for_root(self, root_session: str) -> int:
        """Count currently running subagents across all depths under ``root_session``."""
        count = 0
        for managed in self._by_id.values():
            if managed.record.status != "running":
                continue
            if self._root_session_for(managed.record.parentSession) == root_session:
                count += 1
        return count

    async def invoke(
        self,
        parent_session: str,
        prompt: str,
        *,
        role: str = "general",
        preset: str | None = None,
        mode: SubagentMode = "spawn",
        parent_depth: int | None = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> SubagentRecord:
        """Launch a delegated child agent under ``parent_session``."""
        if not prompt or not prompt.strip():
            raise HarnessError("prompt must be a non-empty string", "INVALID_REQUEST")
        if mode not in ("spawn", "fork"):
            raise HarnessError(f'unsupported subagent mode "{mode}"; expected "spawn" or "fork"', "INVALID_REQUEST")

        current_depth = self._depth_for_session(parent_session, parent_depth)
        next_depth = current_depth + 1
        if next_depth > self.max_depth:
            raise HarnessError(
                f"delegation depth {next_depth} exceeds maximum allowed depth {self.max_depth}",
                "DELEGATION_DEPTH_EXCEEDED",
                details={"depth": next_depth, "maxDepth": self.max_depth},
            )

        if self.max_parallel is not None:
            root_session = self._root_session_for(parent_session)
            running = self._running_count_for_root(root_session)
            if running >= self.max_parallel:
                raise HarnessError(
                    f"running subagents ({running}) reached parallel limit ({self.max_parallel})",
                    "SUBAGENT_CAPACITY_EXCEEDED",
                    details={"running": running, "maxParallel": self.max_parallel},
                )

        req_provider = provider.strip() if isinstance(provider, str) and provider.strip() else None
        req_model = model.strip() if isinstance(model, str) and model.strip() else None

        provisional_id = f"sub_{uuid.uuid4().hex[:10]}"
        record = SubagentRecord(
            id=provisional_id,
            parentSession=parent_session,
            role=role.strip() or "general",
            mode=mode,
            prompt=prompt,
            preset=preset,
            requestedProvider=req_provider if self.allow_model_choice else None,
            requestedModel=req_model if self.allow_model_choice else None,
            delegationDepth=next_depth,
            status="running",
            startedAt=_now_ms(),
        )

        # When backed by a live DSH session store, materialize the canonical v4 child
        # session synchronously before returning so its UUID is durable immediately.
        if self._session_preparer is not None:
            prepared = self._session_preparer(record)
            child_session_id = await prepared if asyncio.iscoroutine(prepared) else str(prepared)
            if child_session_id:
                record.id = child_session_id
                record.sessionId = child_session_id

        managed = _ManagedSubagent(record)
        self._by_parent.setdefault(parent_session, {})[record.id] = managed
        self._by_id[record.id] = managed

        self._launch_driver(managed, prompt)
        return record

    def _resolve(self, parent_session: str, agent_id: str) -> _ManagedSubagent:
        group = self._by_parent.get(parent_session)
        if group and agent_id in group:
            return group[agent_id]
        # Allow lookup by sessionId alias if caller passed child session UUID.
        if group:
            for item in group.values():
                if item.record.sessionId == agent_id:
                    return item
        known = self._by_id.get(agent_id)
        if known and self._root_session_for(parent_session) == self._root_session_for(known.record.parentSession):
            return known
        # Cold recovery after process restart (matches 0.2.2-rc.5 manager.ts:1185 restoreTarget).
        if self._restorer is not None:
            restored = self._restorer(parent_session, agent_id)
            if restored is not None:
                managed = _ManagedSubagent(restored)
                if restored.status != "running":
                    managed.done.set()
                self._by_parent.setdefault(restored.parentSession, {})[restored.id] = managed
                self._by_id[restored.id] = managed
                return managed
        raise HarnessError(f'subagent "{agent_id}" not found', "SUBAGENT_NOT_FOUND")

    def list(self, parent_session: str) -> list[SubagentRecord]:
        """List all child subagents launched by ``parent_session``."""
        group = self._by_parent.get(parent_session, {})
        records = [item.record for item in group.values()]
        records.sort(key=lambda r: r.startedAt)
        return records

    def get(self, parent_session: str, agent_id: str) -> SubagentRecord:
        """Return one subagent record."""
        return self._resolve(parent_session, agent_id).record

    async def wait_agent(
        self,
        parent_session: str,
        agent_id: str,
        *,
        timeout_seconds: float | None = None,
    ) -> SubagentRecord:
        """Wait until ``agent_id`` finishes (or raise ``SUBAGENT_TIMEOUT``)."""
        managed = self._resolve(parent_session, agent_id)
        try:
            await asyncio.wait_for(managed.done.wait(), timeout=timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise HarnessError(
                f'timed out waiting for subagent "{agent_id}"',
                "SUBAGENT_TIMEOUT",
                details={"agentId": agent_id, "timeoutSeconds": timeout_seconds},
            ) from exc
        return managed.record

    def wake_for_user(self, parent_session: str, agent_id: str) -> None:
        """Run an already queued human message under the same owner as delegated work."""
        managed = self._resolve(parent_session, agent_id)
        if managed.task is not None and not managed.task.done():
            return  # Agent.run drains messages queued during a live turn.
        managed.record.status = "running"
        managed.record.error = None
        managed.record.endedAt = None
        self._launch_driver(managed, None)

    async def send_message(
        self,
        parent_session: str,
        agent_id: str,
        message: str,
        *,
        sender: str = "parent",
    ) -> dict[str, Any]:
        """Deliver an inter-agent follow-up message to ``agent_id``.

        If a live session runner is attached and the child already settled, this
        re-activates the child session for a real continuation turn (matching
        DSH's continuable subagent semantics) so a subsequent ``wait_agent``
        returns the child's updated reply.
        """
        if not message or not message.strip():
            raise HarnessError("message must be non-empty", "INVALID_REQUEST")
        managed = self._resolve(parent_session, agent_id)
        self.check_resume(parent_session, agent_id)
        if managed.record.sessionId == parent_session:
            raise HarnessError("Cannot send a message to self", "INVALID_REQUEST")
        if sender == "parent" and managed.record.parentSession != parent_session:
            sender = parent_session
        entry = {
            "id": f"msg_{uuid.uuid4().hex[:8]}",
            "sender": sender,
            "content": message,
            "createdAt": _now_ms(),
        }
        managed.record.messages.append(entry)

        if self._has_custom_runner:
            if managed.task is None or managed.task.done():
                managed.record.status = "running"
                managed.record.error = None
                managed.record.endedAt = None
                follow_up = f"Agent {sender} sent a message:\n{message}"
                self._launch_driver(managed, follow_up)
            else:
                await managed.inbox.put(entry)
        else:
            await managed.inbox.put(entry)

        return entry

    async def stop_agent(self, parent_session: str, agent_id: str) -> SubagentRecord:
        """Cancel a running subagent and mark it stopped."""
        managed = self._resolve(parent_session, agent_id)
        record = managed.record
        if record.parentSession != parent_session:
            raise HarnessError("Only the direct parent may stop a child", "SUBAGENT_NOT_FOUND")
        if record.status == "running":
            record.status = "stopped"
            record.endedAt = _now_ms()
            if self._canceller is not None:
                res = self._canceller(record)
                if asyncio.iscoroutine(res):
                    await res
            if managed.task is not None and not managed.task.done():
                managed.task.cancel()
                try:
                    await managed.task
                except asyncio.CancelledError:
                    pass
            managed.done.set()
        return record

    async def close_all(self) -> None:
        """Cancel all running subagent tasks."""
        tasks: list[asyncio.Task[Any]] = []
        for managed in list(self._by_id.values()):
            if managed.record.status == "running":
                managed.record.status = "stopped"
                managed.record.endedAt = _now_ms()
                if self._canceller is not None:
                    try:
                        res = self._canceller(managed.record)
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception:  # noqa: BLE001 - best-effort teardown
                        pass
                managed.done.set()
            if managed.task is not None and not managed.task.done():
                managed.task.cancel()
                tasks.append(managed.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------------------
# Model-facing tools
# ---------------------------------------------------------------------------


class InvokeSubagentTool(ToolDefinition):
    """Delegate a focused task to a child subagent backed by a real child session."""

    name = "invoke_subagent"
    description = (
        "Launch an asynchronous child subagent with a role and task prompt. "
        "Supports 'spawn' (fresh empty session) and 'fork' (one-time copy of parent completed turns)."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "role": {"type": "string", "description": "Short role title for the child subagent."},
            "prompt": {"type": "string", "description": "Clear actionable instructions for the child subagent."},
            "mode": {
                "type": "string",
                "enum": ["spawn", "fork"],
                "description": "'spawn' starts an empty child session; 'fork' seeds once from parent completed turns.",
            },
            "preset": {"type": "string", "description": "Optional agent preset id (spawn mode)."},
            "provider": {
                "type": "string",
                "description": "Optional model provider id (honored only when allowModelChoice is enabled).",
            },
            "model": {
                "type": "string",
                "description": "Optional model id or 'provider/model' route (honored only when allowModelChoice is enabled).",
            },
            "wait": {"type": "boolean", "description": "Whether to wait for completion before returning."},
        },
        "required": ["prompt"],
    }

    def __init__(self, manager: SubagentManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        prompt = str(payload.get("prompt") or "")
        role = str(payload.get("role") or "general")
        preset = payload.get("preset")
        raw_provider = payload.get("provider")
        raw_model = payload.get("model")
        raw_mode = str(payload.get("mode") or "spawn").strip().lower()
        mode: SubagentMode = "fork" if raw_mode == "fork" else "spawn"
        record = await self._manager.invoke(
            exec_ctx.session_id,
            prompt,
            role=role,
            preset=str(preset) if preset is not None else None,
            mode=mode,
            provider=str(raw_provider) if isinstance(raw_provider, str) else None,
            model=str(raw_model) if isinstance(raw_model, str) else None,
        )
        if payload.get("wait"):
            record = await self._manager.wait_agent(exec_ctx.session_id, record.id)
        return {"subagent": record.to_dict()}


class WaitAgentTool(ToolDefinition):
    """Wait for new input in the calling agent's next-step inbox.

    1:1 port of DeepSeek Harness 0.2.2-rc.5 ``tool-subagent-control/src/wait-agent.ts``:
    wakes on child completion notices, inter-agent messages, or user steering arriving
    in ``agent.inbox.next_step`` and returns ``{"timedOut": bool}``.
    """

    name = "wait_agent"
    description = (
        "Wait for input at your next step, including agent messages, completion notifications, "
        "and user steering. Returns immediately if new input is pending. `timedOut: false` means "
        "new input is pending."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "timeout_ms": {
                "type": "integer",
                "description": "Wait duration in milliseconds, from 10000 through 3600000. Defaults to 30000.",
            },
        },
        "additionalProperties": False,
    }

    def __init__(
        self,
        manager: SubagentManager,
        *,
        agent_resolver: Callable[[str], Any] | None = None,
        min_timeout_ms: int = WAIT_MIN_TIMEOUT_MS,
    ) -> None:
        self._manager = manager
        self._agent_resolver = agent_resolver
        self._min_timeout_ms = min_timeout_ms
        # Track reported pending message ids per (session_id, call_id) so repeated waits
        # inside one tool execution never spin on already-reported input.
        self._reported: dict[str, tuple[str, set[str]]] = {}

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        raw_timeout = payload.get("timeout_ms")
        timeout_ms = WAIT_DEFAULT_TIMEOUT_MS if raw_timeout is None else raw_timeout
        if (
            not isinstance(timeout_ms, int)
            or isinstance(timeout_ms, bool)
            or timeout_ms < self._min_timeout_ms
            or timeout_ms > WAIT_MAX_TIMEOUT_MS
        ):
            raise HarnessError(
                f"timeout_ms must be an integer from {self._min_timeout_ms} through {WAIT_MAX_TIMEOUT_MS}",
                "WAIT_INVALID_TIMEOUT",
            )

        if self._agent_resolver is None:
            raise HarnessError("wait_agent requires a calling agent", "WAIT_UNAVAILABLE")
        try:
            agent = self._agent_resolver(exec_ctx.session_id)
        except Exception as exc:
            raise HarnessError("wait_agent requires the exact live calling agent", "WAIT_UNAVAILABLE") from exc
        if agent is None or getattr(agent, "inbox", None) is None:
            raise HarnessError("wait_agent requires a calling agent", "WAIT_UNAVAILABLE")

        inbox = agent.inbox
        call_key = exec_ctx.call_id or ""
        prev = self._reported.get(exec_ctx.session_id)
        seen = prev[1] if (prev is not None and prev[0] == call_key) else set()

        def _has_unseen() -> bool:
            pending = inbox.next_step
            if any(msg.id not in seen for msg in pending):
                self._reported[exec_ctx.session_id] = (call_key, {msg.id for msg in pending})
                return True
            return False

        arrived = asyncio.Event()

        def _on_inserted(target: str, _msg: Any) -> None:
            if target == "next-step" and _has_unseen():
                arrived.set()

        # Subscribe before inspecting pending input so an arrival cannot fall between them.
        dispose = inbox.subscribe_inserted(_on_inserted)
        try:
            if exec_ctx.signal is not None and exec_ctx.signal.is_set():
                raise asyncio.CancelledError()
            if _has_unseen():
                return {"timedOut": False}

            wait_arrived = asyncio.create_task(arrived.wait())
            tasks: set[asyncio.Task[Any]] = {wait_arrived}
            wait_abort: asyncio.Task[Any] | None = None
            if exec_ctx.signal is not None:
                wait_abort = asyncio.create_task(exec_ctx.signal.wait())
                tasks.add(wait_abort)
            try:
                done, pending_tasks = await asyncio.wait(
                    tasks,
                    timeout=timeout_ms / 1000.0,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                for t in tasks:
                    try:
                        await t
                    except asyncio.CancelledError:
                        pass

            if wait_abort is not None and wait_abort in done and wait_arrived not in done:
                raise asyncio.CancelledError()
            if wait_arrived in done:
                return {"timedOut": False}
            return {"timedOut": True}
        finally:
            dispose()


class SendAgentMessageTool(ToolDefinition):
    """Send a follow-up message to a delegated subagent (continuing its session if settled)."""

    name = "send_agent_message"
    description = (
        "Send a follow-up message to an existing delegated subagent. "
        "If the subagent already finished its previous turn, this starts a continuation turn."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "agentId": {"type": "string", "description": "Target subagent identifier."},
            "message": {"type": "string", "description": "Message content to deliver."},
        },
        "required": ["agentId", "message"],
    }

    def __init__(self, manager: SubagentManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        agent_id = str(payload.get("agentId") or "")
        message = str(payload.get("message") or "")
        entry = await self._manager.send_message(exec_ctx.session_id, agent_id, message)
        return {"agentId": agent_id, "message": entry}


class StopAgentTool(ToolDefinition):
    """Stop a running child subagent."""

    name = "stop_agent"
    description = "Cancel a running child subagent."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "agentId": {"type": "string", "description": "Identifier of the subagent to stop."},
        },
        "required": ["agentId"],
    }

    def __init__(self, manager: SubagentManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        agent_id = str(payload.get("agentId") or "")
        record = await self._manager.stop_agent(exec_ctx.session_id, agent_id)
        return {"subagent": record.to_dict()}


class ListAgentsTool(ToolDefinition):
    name = "list_agents"
    description = "List the lead and delegated agents. Use sessionId for delegation and team task ownership."
    parameters = {"type": "object", "properties": {}}

    def __init__(self, host: Any) -> None:
        self.host = host

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        manager = self.host.subagents
        return {"agents": self.host.agent_roster(exec_ctx.session_id),
                "running": manager.running_for_root(exec_ctx.session_id), "limit": manager.max_parallel}

    def is_concurrency_safe(self, args: Any) -> bool:
        return True


class RelayTool(ToolDefinition):
    """Same-tree relay into the recipient's durable inbox."""

    name = "send_message"
    description = "Send a message to another agent by list_agents name or session id. Returns acceptance only."
    parameters = {"type": "object", "properties": {"agent": {"type": "string"},
                  "message": {"type": "string"}}, "required": ["agent", "message"]}

    def __init__(self, host: Any) -> None:
        self.host = host

    def target(self, caller: str, address: str) -> str:
        target = self.host.resolve_member(caller, address)
        if target == caller:
            raise HarnessError("Cannot target yourself", "INVALID_REQUEST")
        return target

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        from dsh.contracts import TextBlock, create_user_message

        caller = exec_ctx.session_id
        target = self.target(caller, args["agent"])
        if not args["message"].strip():
            raise HarnessError("Message cannot be empty", "INVALID_REQUEST")
        message = create_user_message([TextBlock(text=args["message"])],
                                      source={"kind": "agent-message", "senderSessionId": caller})
        recipient = self.host.agent_for(target)
        mode = "next-step" if recipient.status_frame()["state"] == "running" else "next-turn"
        self.host.enqueue(target, message, mode=mode)
        return {"messageId": message.id}


class InterruptAgentTool(RelayTool):
    name = "interrupt_agent"
    description = "Interrupt a descendant's active turn without removing it or its own descendants."
    parameters = {"type": "object", "properties": {"agent": {"type": "string"}}, "required": ["agent"]}

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        caller = exec_ctx.session_id
        target = self.target(caller, args["agent"])
        parent = self.host.session(target).header.parentSession
        ancestors = set()
        while parent and parent not in ancestors:
            if parent == caller:
                direct = self.host.session(target).header.parentSession
                await self.host.subagents.stop_agent(direct, target)
                return {"accepted": True}
            ancestors.add(parent)
            parent = self.host.session(parent).header.parentSession
        raise HarnessError("Only an ancestor may interrupt this agent", "INVALID_REQUEST")
