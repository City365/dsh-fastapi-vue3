"""Agent driver: one session, ordered turns, model calls, and tool calls.

Port of ``packages/core/agent-loop/src/agent.ts`` reduced to the parts this
backend owns. A run drains the inbox turn by turn; each turn writes one durable
bracket around its steps:

``turn/start`` → ``user/message`` → ``step/start`` → ``request/header`` →
``system/message`` (only when the assembly changed) → live ``agent/assistant-stream``
frames → ``assistant/message`` → ``tool/call``* → ``tool/result``* → ``step/end``
→ (another step while tools keep the turn open) → ``turn/end``.

Everything the model sees is reconstructable from the log: the request is
derived from :meth:`Session.derive_messages`, the assistant stream is stored in
compressed form on the ``assistant/message`` event, and each ``tool/result``
cites the ``tool/call`` sequence it answers.

Example:
    >>> agent = loop.create_agent(session)  # doctest: +SKIP
    >>> agent.enqueue(create_user_message([TextBlock(text="hi")]))  # doctest: +SKIP
    >>> await agent.run()  # doctest: +SKIP

Deviation:
    * No lifecycle/service machinery: no cordis context, scopes, agent
      registry, maintenance phase, or setup hooks. ``run()`` is the only entry
      point and there is no ``wakeDriver`` latch, because a caller simply calls
      ``run()`` again.
    * One request per step. The upstream retry loop and its
      ``agent/request-error`` waterfall are replaced by ``LoopConfig.retry_limit``
      retries of a failed stream inside the same step; an aborted stream writes
      ``assistant/attempt`` and ends the turn.
    * No ``developer/message`` tool-history updates, ``agent/pre-step`` or
      ``agent/turn-stopping`` waterfalls, ``runtime-context`` projection, or
      ``agent/request`` config proposal: tools and call config are fixed per
      agent, and the runtime context snapshot is not modeled.
    * The first system prompt is written once when the run starts (before
      ``turn/start``) so the system head stays at surface node 0 while the user
      message still precedes ``step/start``; later steps write
      ``system/message`` only when the assembly text changed.
    * ``LoopConfig.max_steps`` stops a runaway turn with ``turn/end{completed}``
      instead of raising.
    * ``request/context`` carries the adapter's declared ``contextWindow`` when
      ``LlmRuntime.resolve_model`` reports one, so the token meter and the client
      pressure bar can size the window. A route that declares no capacity omits
      the field: a guessed or zero budget would price as if it were real.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from dsh.contracts.errors import TOOL_ABORTED, TOOL_ABORTED_BEFORE_DISPATCH, HarnessError
from dsh.contracts.events import (
    AbortedTurnEnd,
    AssistantAttemptData,
    AssistantMessageData,
    BlockedTurnEnd,
    CompletedTurnEnd,
    EpochHeader,
    ErrorTurnEnd,
    LlmRetryData,
    LlmRetryStartedData,
    MaxTokensTurnEnd,
    RequestContext,
    RequestHeaderData,
    StepEndData,
    StepStartData,
    SystemMessageData,
    ToolCallData,
    ToolResultData,
    TurnEndData,
    TurnEndReason,
    TurnStartData,
)
from dsh.contracts.llm import (
    AssistantStreamRecord,
    FinishChunk,
    GenerateOptions,
    LlmCallConfig,
    LlmFailure,
    ReasoningDeltaChunk,
    TextDeltaChunk,
    TimedStreamChunk,
    TokenUsage,
    ToolCallDeltaChunk,
)
from dsh.contracts.messages import (
    ContentBlock,
    TextBlock,
    ToolCallBlock,
    UserMessage,
    create_assistant_message,
    create_tool_result_message,
)
from dsh.contracts.tools import ToolErrorInfo, ToolExecutionFailure, ToolFailure
from dsh.core.inbox import Inbox
from dsh.core.session import Session, now_ms
from dsh.llm.assembler import BlockAssembler
from dsh.llm.stream_records import accumulate, expand
from dsh.llm.token_meter.meter import canonical_header, header_equals

if TYPE_CHECKING:  # pragma: no cover - typing only, the modules own the runtime
    from dsh.llm.runtime import LlmRuntime
    from dsh.tools.pipeline import ToolExecutionResult, ToolPipeline
    from dsh.tools.registry import ToolRegistry

    from dsh.core.system_prompt import SystemPromptAssembler

_LOG = logging.getLogger(__name__)

__all__ = [
    "Agent",
    "AgentStatus",
    "LoopConfig",
    "expand_stream",
]


class AgentStatus(str, Enum):
    """Externally visible driver state."""

    idle = "idle"
    running = "running"
    maintenance = "maintenance"
    cancelled = "cancelled"


RETRYABLE_FAILURE_CODES: frozenset[str] = frozenset(
    {
        "RATE_LIMIT",
        "PROVIDER_ERROR",
        "TRANSPORT",
        "TIMEOUT",
        "SERVER",
        "STREAM_CLOSED",
        "EMPTY_RESPONSE",
    }
)
"""Failure codes eligible for automatic exponential-backoff retry."""

NON_RETRYABLE_FAILURE_CODES: frozenset[str] = frozenset(
    {
        "MISSING_CREDENTIAL",
        "AUTH",
        "INSUFFICIENT_QUOTA",
        "QUOTA",
        "NOT_FOUND",
        "CONTEXT_WINDOW_EXCEEDED",
        "CONTENT_REFUSED",
        "MALFORMED_RESPONSE",
        "UNSUPPORTED_STOP_REASON",
        "UNSUPPORTED_REASONING_EFFORT",
        "ABORTED",
        "NO_ADAPTER",
    }
)
"""Failure codes that never succeed on blind retry."""


def _is_retryable_failure(failure: LlmFailure) -> bool:
    """Decide whether a provider failure warrants an automatic retry.

    Matches ``dsh-llm-retry`` classification: transient rate limits, timeouts,
    transport drops, and 5xx server failures retry; credential, auth, quota,
    and 4xx client errors fail fast without wasting attempts.

    :param failure: normalized provider failure record.
    :returns: ``True`` when the step may retry with backoff.
    """
    code = getattr(failure, "code", "") or ""
    if code in NON_RETRYABLE_FAILURE_CODES:
        return False
    if code in RETRYABLE_FAILURE_CODES:
        return True
    status = getattr(failure, "status", None)
    if isinstance(status, int) and (status in (408, 429) or 500 <= status <= 599):
        return True
    return False


@dataclass
class LoopConfig:
    """Per-loop driver settings.

    :param model: default call configuration for agents created by the loop.
    :param max_steps: optional ceiling on steps inside one turn; ``None``
        matches upstream ``agent-loop`` (no hard step truncation).
    :param retry_limit: stream retries allowed inside one step on a retryable model error.
    :param retry_base_delay_ms: initial exponential backoff delay in milliseconds.
    :param retry_max_delay_ms: ceiling on exponential backoff delay in milliseconds.
    """

    model: LlmCallConfig = field(default_factory=LlmCallConfig)
    max_steps: int | None = None
    max_parallel_tools: int = 8
    retry_limit: int = 2
    retry_base_delay_ms: int = 200
    retry_max_delay_ms: int = 8_000


def expand_stream(records: Sequence[AssistantStreamRecord]) -> list[TimedStreamChunk]:
    """Expand stored compact stream records back into timed chunks.

    :param records: compressed ``assistant/message`` stream records.
    :returns: the expanded timed chunk list.
    """
    return expand(records)


class _Aborted(Exception):
    """The caller cancelled the running activity."""


class _StreamFailure(Exception):
    """The model stream ended with a provider failure."""

    def __init__(self, failure: LlmFailure) -> None:
        super().__init__(failure.message)
        self.failure = failure


@dataclass
class _StreamOutcome:
    """Settled result of one model stream."""

    blocks: list[ContentBlock]
    records: list[AssistantStreamRecord]
    usage: TokenUsage | None
    finish_kind: str
    replay_state: Any = None


class Agent:
    """Drives one session through turn and step boundaries.

    :param session: the session this agent owns.
    :param llm: model runtime providing ``stream(options)``.
    :param tools: tool registry providing ``schemas()``.
    :param pipeline: tool executor providing ``execute(...)``.
    :param prompt: system-prompt assembler.
    :param config: loop settings.
    :param model: per-agent call configuration overriding ``config.model``.
    """

    def __init__(
        self,
        *,
        session: Session,
        llm: "LlmRuntime",
        tools: "ToolRegistry",
        pipeline: "ToolPipeline",
        prompt: "SystemPromptAssembler",
        config: LoopConfig,
        model: LlmCallConfig | None = None,
        repeat_guard: Any | None = None,
        tool_filter: Callable[[Session, Sequence[Any]], list[Any]] | None = None,
        dynamic_prompt_provider: Callable[[Session], Sequence[str]] | None = None,
        pre_step_provider: Callable[[Session, Sequence[UserMessage]], Any] | None = None,
        turn_stopping_hooks: Sequence[Callable[..., Any]] | None = None,
    ) -> None:
        self.session = session
        self._llm = llm
        self._tools = tools
        self._pipeline = pipeline
        self._prompt = prompt
        self.config = config
        self._model = model
        self._repeat_guard = repeat_guard
        self._tool_filter = tool_filter
        self._dynamic_prompt_provider = dynamic_prompt_provider
        self._pre_step_provider = pre_step_provider
        self.prepare_references: Callable | None = None
        self.request_context_provider: Callable[
            [int, int, Sequence[UserMessage], bool], Sequence[UserMessage]
        ] | None = None
        self._turn_stopping_hooks: list[Callable[..., Any]] = list(turn_stopping_hooks or ())
        self._status = AgentStatus.idle
        self._sinks: list[Callable[[dict[str, Any]], None]] = []
        self._abort = asyncio.Event()
        self._maintenance_abort: asyncio.Event | None = None
        self._wake_requested = False
        self._on_wake_after_maintenance: Callable[[], None] | None = None
        self._cancelled = False
        self._turn = 0
        self._step = 0
        self._active_chunks: list[TimedStreamChunk] | None = None
        self._idle_waiters: list[asyncio.Future[None]] = []
        # Match 0.2.2-rc.5 ReactLoopAgent: each attached Agent instance logs its
        # own initial/resume request/header anchor and tracks surface generation.
        self._request_header_logged = False
        self._request_surface_generation = self.session.surface.content_generation
        self.inbox = Inbox(session, on_next_turn_changed=lambda rows: self._emit({"type": "agent/queue", "messages": rows}))
        self._restore_from_log()

    def on_turn_stopping(self, hook: Callable[..., Any]) -> Callable[[], None]:
        """Register a serial ``agent/turn-stopping`` listener for this agent.

        Listeners run when a turn is about to settle with an empty ``next-step``
        queue and may call :meth:`enqueue_step` to continue the turn.

        :param hook: callable accepting ``(turn, signal)`` (sync or async).
        :returns: a disposer removing this listener.
        """
        self._turn_stopping_hooks.append(hook)

        def dispose() -> None:
            try:
                self._turn_stopping_hooks.remove(hook)
            except ValueError:
                return

        return dispose

    # -- identity ---------------------------------------------------------

    @property
    def session_id(self) -> str:
        """The owning session's identity.

        :returns: the session id.
        """
        return self.session.id

    @property
    def status(self) -> AgentStatus:
        """Current driver state.

        :returns: the agent status.
        """
        return self._status

    def status_frame(self) -> dict[str, Any]:
        """Project the driver state for the wire snapshot.

        :returns: ``{"turn", "step", "state"}``.
        """
        return {"turn": self._turn, "step": self._step, "state": self._status.value}

    def set_model(self, model: LlmCallConfig) -> None:
        """Update this agent's model route for subsequent steps.

        :param model: replacement per-agent call configuration.
        """
        self._model = model

    def current_model(self) -> LlmCallConfig:
        """Read the effective model configuration for this agent.

        :returns: the per-agent call config, or the loop default.
        """
        return self._call_config()

    # -- input ------------------------------------------------------------

    def enqueue(self, message: UserMessage) -> None:
        """Queue one message as its own turn.

        :param message: user or injected message to run.
        """
        if self._repeat_guard is not None:
            source = getattr(message, "source", None)
            if getattr(source, "kind", None) == "user" and getattr(source, "producer", None) != "repeat-tool-reminder":
                self._repeat_guard.reset(self.session.id)
        if message.source.kind == "user":
            self.inbox.wake_parked()
        self.inbox.append("next-turn", message)

    def enqueue_step(self, message: UserMessage) -> None:
        """Queue one message for the next step of the running turn.

        :param message: message to merge into the next step.
        """
        if message.source.kind == "user":
            self.inbox.wake_parked()
        self.inbox.append("next-step", message)

    # -- frames -----------------------------------------------------------

    def subscribe(self, sink: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        """Register a live-frame observer (frames never enter the log).

        :param sink: callable receiving each frame dict.
        :returns: a disposer that removes this sink.
        """
        self._sinks.append(sink)

        def unsubscribe() -> None:
            try:
                self._sinks.remove(sink)
            except ValueError:
                return

        return unsubscribe

    def _emit(self, frame: dict[str, Any]) -> None:
        """Publish one live frame to every sink.

        :param frame: frame dict to publish.
        """
        for sink in tuple(self._sinks):
            try:
                sink(frame)
            except Exception:  # noqa: BLE001 - subscriber failures are contained per sink
                _LOG.exception("agent frame sink failed")

    def _emit_status(self) -> None:
        """Publish the current driver state."""
        self._emit(
            {
                "type": "agent/status",
                "status": self._status.value,
                "turn": self._turn,
                "step": self._step,
            }
        )

    def active_stream_frames(self) -> list[dict[str, Any]]:
        """Capture the current attempt at the same boundary as a new subscription."""
        if self._active_chunks is None:
            return []
        frames = [{"frame": "start", "turn": self._turn, "step": self._step}]
        for item in self._active_chunks:
            frame = _chunk_frame(item.chunk)
            if frame is not None:
                frames.append(frame)
        return frames

    def _emit_stream(self, frame: dict[str, Any]) -> None:
        """Publish one assistant-stream frame.

        :param frame: the inner frame dict.
        """
        self._emit({"type": "agent/assistant-stream", "frame": frame})

    # -- lifecycle --------------------------------------------------------

    def set_wake_callback(self, callback: Callable[[], None] | None) -> None:
        """Register the host callback invoked when maintenance exits with latched pending input."""
        self._on_wake_after_maintenance = callback

    def request_wake(self) -> bool:
        """Check whether the driver can start immediately, or latch wakeup behind maintenance.

        Matches 0.2.2-rc.5 ``Agent.wakeDriver``: while in ``maintenance``, new input
        is admitted into the inbox and its wakeup is latched for replay after maintenance exits.

        :returns: ``True`` when the caller may start ``run()`` immediately; ``False`` when latched.
        """
        if self._status is AgentStatus.maintenance:
            if self._maintenance_abort is None or not self._maintenance_abort.is_set():
                self._wake_requested = True
            return False
        return self._status is not AgentStatus.running

    async def run_maintenance(self, job: Callable[[asyncio.Event], Any]) -> Any:
        """Execute an exclusive idle-session maintenance job (e.g. manual compaction or switch guard).

        1:1 port of DeepSeek Harness 0.2.2-rc.5 ``Agent.runMaintenance``:
        transitions ``status`` from ``idle`` to ``maintenance``, latches any incoming
        wakeups until maintenance exits, and replays the wakeup in ``finally`` once
        the agent returns to ``idle`` if pending inbox input exists.
        """
        if self._status is not AgentStatus.idle or self.inbox.has_pending:
            raise RuntimeError(f'agent "{self.session.id}" already has active work')
        maintenance_abort = asyncio.Event()
        self._maintenance_abort = maintenance_abort
        self._wake_requested = False
        self._status = AgentStatus.maintenance
        self._emit_status()
        try:
            result = job(maintenance_abort)
            if inspect.isawaitable(result):
                return await result
            return result
        finally:
            should_wake = self._wake_requested and self.inbox.has_runnable and not maintenance_abort.is_set()
            self._maintenance_abort = None
            self._wake_requested = False
            self._status = AgentStatus.idle
            self._emit_status()
            self._resolve_idle()
            if should_wake and self._on_wake_after_maintenance is not None:
                self._on_wake_after_maintenance()

    def cancel(self, *, keep_inbox: bool = False) -> None:
        """Cancel the live activity, optionally retaining queued input.

        A running turn settles at its next chunk or step boundary and writes
        ``turn/end{reason:{kind:"aborted",reason:{kind:"user"}}}``.
        """
        if not keep_inbox:
            self.inbox.clear()
        self._wake_requested = False
        if self._status is AgentStatus.running:
            self._abort.set()
        elif self._status is AgentStatus.maintenance and self._maintenance_abort is not None:
            self._maintenance_abort.set()

    async def run(self) -> None:
        """Drain the inbox, running one turn per queued prompt.

        :raises RuntimeError: when the agent is already running or in maintenance.
        """
        if self._status is AgentStatus.running:
            raise RuntimeError(f'agent "{self.session.id}" is already running')
        if self._status is AgentStatus.maintenance:
            raise RuntimeError(f'agent "{self.session.id}" is in maintenance')
        self._abort = asyncio.Event()
        self._cancelled = False
        self._status = AgentStatus.running
        self._emit_status()
        try:
            while self.inbox.has_runnable and not self._abort.is_set():
                await self._run_turn()
        finally:
            self._status = AgentStatus.cancelled if self._cancelled else AgentStatus.idle
            self._emit_status()
            # A finished run starts a fresh overflow-recovery sequence.
            hooks = getattr(self, "compaction", None)
            if hooks is not None:
                hooks.note_idle(self)
            self._resolve_idle()

    async def when_idle(self) -> None:
        """Wait until the current run or maintenance activity (if any) has finished."""
        while self._status in (AgentStatus.running, AgentStatus.maintenance):
            future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._idle_waiters.append(future)
            await future

    def _resolve_idle(self) -> None:
        """Release every waiter blocked in :meth:`when_idle`."""
        waiters, self._idle_waiters = self._idle_waiters, []
        for future in waiters:
            if not future.done():
                future.set_result(None)

    def _check_aborted(self) -> None:
        """Raise when the caller cancelled the activity.

        :raises _Aborted: when the cancellation event is set.
        """
        if self._abort.is_set():
            raise _Aborted()

    # -- prompt -----------------------------------------------------------

    def _effective_schemas(self) -> list[Any]:
        """Return tool schemas filtered for the current session state (e.g. team mode)."""
        raw = list(self._tools.schemas())
        if self._tool_filter is not None:
            try:
                return list(self._tool_filter(self.session, raw))
            except Exception:  # noqa: BLE001 - filter errors fall back to unfiltered schemas
                _LOG.debug("tool_filter raised; falling back to unfiltered schemas", exc_info=True)
        return raw

    def _assemble_prompt(self, schemas: Sequence[Any]) -> str:
        """Invoke the prompt assembler, passing session ``cwd`` and dynamic sections when supported."""
        session_cwd = self.session.header.cwd
        try:
            params = inspect.signature(self._prompt.assemble).parameters
        except (TypeError, ValueError):
            params = {}
        options: dict[str, Any] = {"tools": schemas}
        if session_cwd and ("cwd" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())):
            options["cwd"] = session_cwd
        if "model" in params:
            options["model"] = self._call_config().model
        base_text = self._prompt.assemble(**options)
        sdk = getattr(self._tools, "prompt_sdk", None)
        if callable(sdk):
            base_text += "\n\n" + sdk()

        if self._dynamic_prompt_provider is not None:
            try:
                extras = [
                    part.strip()
                    for part in self._dynamic_prompt_provider(self.session)
                    if isinstance(part, str) and part.strip()
                ]
            except Exception:  # noqa: BLE001 - dynamic prompt errors do not break assembly
                extras = []
            if extras:
                extra_block = "\n\n".join(extras)
                return f"{base_text}\n\n{extra_block}" if base_text else extra_block
        return base_text

    # -- turn -------------------------------------------------------------

    async def _dispatch_turn_stopping(self, turn: int) -> None:
        """Run registered ``agent/turn-stopping`` listeners serially.

        :param turn: owning turn number.
        """
        for hook in tuple(self._turn_stopping_hooks):
            self._check_aborted()
            result = hook(turn, self._abort)
            if inspect.isawaitable(result):
                await result
            self._check_aborted()

    async def _run_turn(self) -> None:
        """Run one turn from ``turn/start`` to ``turn/end``."""
        turn = self._turn + 1
        self._turn = turn
        self._step = 0
        self.session.append("turn/start", TurnStartData(turn=turn))
        turn_ends: TurnEndReason | None = None
        reason: TurnEndReason = CompletedTurnEnd()
        try:
            target: str = "next-turn"
            while True:
                self._check_aborted()
                step = self._step + 1
                if self.config.max_steps is not None and step > self.config.max_steps:
                    turn_ends = BlockedTurnEnd()
                    break
                claimed = self.inbox.claim(target, turn)  # type: ignore[arg-type]
                if turn_ends is not None and not claimed:
                    break
                # A removed waking message or an empty initial claim still owns
                # the turn boundary, but spends no model call.
                if self._step == 0 and not claimed:
                    turn_ends = CompletedTurnEnd()
                    break
                try:
                    step_messages = self.prepare_references(claimed) if self.prepare_references else list(claimed)
                except HarnessError as error:
                    raise _StreamFailure(LlmFailure(message=error.message, code=error.code)) from error
                self._step = step
                if self._pre_step_provider is not None:
                    try:
                        injected = self._pre_step_provider(self.session, claimed)
                        if inspect.isawaitable(injected):
                            injected = await injected
                        for extra_msg in injected or ():
                            step_messages.append(extra_msg)
                    except Exception:  # noqa: BLE001 - pre-step injection errors never abort the turn
                        _LOG.warning("pre_step_provider failed for session %s", self.session.id, exc_info=True)
                # Pressure compaction runs between ``turn/start`` and
                # ``step/start``: an automatic transaction must be enclosed in a
                # turn, and the claimed input must still be recoverable if it fails.
                hooks = getattr(self, "compaction", None)
                if hooks is not None:
                    await hooks.before_step(self, self._abort)
                self.session.append("step/start", StepStartData(turn=turn, step=step))
                try:
                    step_end = await self._run_step(turn, step, step_messages)
                    # max-tokens stays sticky: a later completed step must not
                    # downgrade the turn outcome.
                    if turn_ends is None or getattr(turn_ends, "kind", None) != "max-tokens":
                        turn_ends = step_end
                finally:
                    self.session.append("step/end", StepEndData(turn=turn, step=step))
                self._check_aborted()
                if turn_ends is not None and not self.inbox.can_claim("next-step"):
                    await self._dispatch_turn_stopping(turn)
                    self._check_aborted()
                if turn_ends is not None and not self.inbox.can_claim("next-step"):
                    break
                target = "next-step"
            reason = turn_ends if turn_ends is not None else CompletedTurnEnd()
        except _Aborted:
            reason = AbortedTurnEnd(reason={"kind": "user"})
            self._cancelled = True
        except _StreamFailure as failure:
            reason = ErrorTurnEnd(error=failure.failure)
        finally:
            self.session.append("turn/end", TurnEndData(turn=turn, reason=reason))
            self.inbox.settle_turn(getattr(reason, "kind", "completed"))

    # -- step -------------------------------------------------------------

    async def _run_step(
        self, turn: int, step: int, step_messages: Sequence[UserMessage] = ()
    ) -> TurnEndReason | None:
        """Run one step: request, model stream, assistant message, tools.

        1:1 port of DeepSeek Harness 0.2.2-rc.5 ``agent-loop/src/agent.ts:441-485``:
        commits ``system/message(turn, step)`` before ``user/message`` inside the
        open step so ``system/message`` occupies surface node 0 with positive
        ``turn``/``step`` and satisfies v4 format validation, then writes
        ``request/header``.

        :param turn: owning turn.
        :param step: owning step.
        :param step_messages: claimed + pre-step injected user messages admitted on attempt 1.
        :returns: a terminal turn-end reason, or ``None`` when tools keep the turn open.
        """
        attempts = 0
        retry_id: str | None = None
        first_attempt = True
        while True:
            schemas = self._effective_schemas()
            # Match 0.2.2-rc.5 ctx.on('agent/request'): before committing a model
            # switch into request/header, check and compact against the TARGET model's
            # context window. On failure, preserve the previous committed model.
            hooks = getattr(self, "compaction", None)
            if hooks is not None and callable(getattr(hooks, "before_request", None)):
                try:
                    await hooks.before_request(self, self._call_config(), self._abort)
                except HarnessError as error:
                    if error.code == "MODEL_SWITCH_COMPACTION_FAILED":
                        prev = self.session.request_header()
                        if prev is not None and isinstance(prev.config, dict):
                            prev_p = prev.config.get("provider")
                            prev_m = prev.config.get("model")
                            if isinstance(prev_p, str) and prev_p and isinstance(prev_m, str) and prev_m:
                                self._model = LlmCallConfig.model_validate(prev.config)
                        raise _StreamFailure(
                            LlmFailure(message=error.message, code="MODEL_SWITCH_COMPACTION_FAILED")
                        ) from error
                    raise
            supplemental_system = self._write_system_message(turn, step, schemas)
            context_messages = (
                self.request_context_provider(turn, step, step_messages if first_attempt else (), first_attempt)
                if self.request_context_provider is not None else ()
            )
            if first_attempt:
                for message in step_messages:
                    self.session.append("user/message", message, surface_op="append")
                self.inbox.commit_claims()
                first_attempt = False
            for message in context_messages:
                self.session.append("user/message", message, surface_op="append")
            self._write_request_header(turn, step, schemas)
            self._check_aborted()
            try:
                outcome = await self._stream(turn, step, schemas, supplemental_system=supplemental_system)
            except _StreamFailure as failure:
                if failure.failure.code == "IMAGE_OFFLOAD_REQUIRED":
                    from dsh.core.image_offload import offload_images

                    self._check_aborted()
                    if offload_images(self.session, self.session.surface.nodes, failure.failure.offloadImages):
                        continue
                # A provider-confirmed context overflow is retryable once the
                # surface was genuinely reduced; the seam owns the retry budget
                # and answers ``False`` when nothing changed.
                hooks = getattr(self, "compaction", None)
                if (
                    hooks is not None
                    and getattr(failure.failure, "code", "") == "CONTEXT_WINDOW_EXCEEDED"
                    and await hooks.recover_overflow(self, self._abort)
                ):
                    continue
                attempts += 1
                if attempts <= self.config.retry_limit and _is_retryable_failure(failure.failure):
                    provider_delay = getattr(failure.failure, "providerRetryAfterMs", None)
                    if (
                        isinstance(provider_delay, (int, float))
                        and not isinstance(provider_delay, bool)
                        and math.isfinite(provider_delay)
                        and provider_delay > 0
                    ):
                        if provider_delay > self.config.retry_max_delay_ms:
                            raise
                        delay_ms: int | float = provider_delay
                    else:
                        delay_ms = min(
                            self.config.retry_base_delay_ms * (2 ** (attempts - 1)),
                            self.config.retry_max_delay_ms,
                        )
                    if retry_id is None:
                        retry_id = str(uuid.uuid4())
                    policy_key = json.dumps(
                        [
                            "normal",
                            self.config.retry_limit,
                            sorted(RETRYABLE_FAILURE_CODES),
                            self.config.retry_base_delay_ms,
                            self.config.retry_max_delay_ms,
                            0,
                        ],
                        separators=(",", ":"),
                    )
                    self.session.append(
                        "llm/retry",
                        LlmRetryData(
                            retryId=retry_id,
                            turn=turn,
                            step=step,
                            provider=self._call_config().provider,
                            mode="normal",
                            policyKey=policy_key,
                            retry=attempts,
                            maxRetries=self.config.retry_limit,
                            delayMs=delay_ms,
                            failure=failure.failure,
                        ),
                    )
                    await self._sleep_abortable(delay_ms / 1000.0)
                    self.session.append(
                        "llm/retry-started",
                        LlmRetryStartedData(
                            retryId=retry_id,
                            turn=turn,
                            step=step,
                            retry=attempts,
                        ),
                    )
                    continue
                raise
            message = create_assistant_message(
                outcome.blocks,
                self._call_config().provider,
                self._call_config().model,
                outcome.replay_state,
            )
            self.session.append(
                "assistant/message",
                AssistantMessageData(
                    turn=turn,
                    step=step,
                    message=message,
                    stream=outcome.records,
                    usage=outcome.usage,
                ),
                surface_op="append",
            )
            # A committed response starts a fresh overflow-recovery sequence even
            # when tool calls continue the same turn into another request.
            hooks = getattr(self, "compaction", None)
            if hooks is not None:
                hooks.note_success(self)
            if outcome.finish_kind == "max-tokens":
                return MaxTokensTurnEnd()
            calls = [block for block in outcome.blocks if isinstance(block, ToolCallBlock)]
            if not calls:
                return CompletedTurnEnd()
            concluded = await self._run_tools(turn, step, calls)
            return CompletedTurnEnd() if concluded else None

    def _call_config(self) -> LlmCallConfig:
        """Resolve the call configuration in force.

        :returns: the per-agent configuration, or the loop default.
        """
        return self._model or self.config.model

    def _write_request_header(
        self,
        turn: int,
        step: int,
        schemas: Sequence[Any],
        *,
        starts_request_series: bool = False,
    ) -> None:
        """Log ``request/header`` matching 0.2.2-rc.5 ``ReactLoopAgent.buildRequest()``.

        A newly attached agent always logs its first request with ``initial`` (no
        prior header) or ``resume`` (existing baseline). Subsequent requests log
        ``change`` when the canonical header differs, or ``series`` when the
        surface content generation advanced.

        :param turn: owning turn.
        :param step: owning step.
        :param schemas: tool schemas offered to the model by this step.
        :param starts_request_series: whether a pre-step hook marked a new series.
        """
        config = self._call_config()
        surface_generation = self.session.surface.content_generation
        header = EpochHeader(
            config=config.model_dump(mode="json", by_alias=True, exclude_none=True),
            tools=list(schemas) if schemas else None,
        )
        baseline = self.session.request_header()
        starts_series = starts_request_series or (self._request_surface_generation != surface_generation)
        if not self._request_header_logged:
            self.session.append(
                "request/header",
                RequestHeaderData(
                    header=header,
                    reason="initial" if baseline is None else "resume",
                    startsSeries=True if starts_series else None,
                ),
            )
            self._request_header_logged = True
        elif baseline is None or not header_equals(canonical_header(baseline), canonical_header(header)):
            self.session.append(
                "request/header",
                RequestHeaderData(
                    header=header,
                    reason="change",
                    startsSeries=True if starts_series else None,
                ),
            )
        elif starts_series:
            self.session.append("request/header", RequestHeaderData(header=header, reason="series"))
        self._request_surface_generation = surface_generation
        self._write_request_context()

    def _write_request_context(self) -> None:
        """Log the resolved route metadata, including its context capacity.

        Mirrors 0.2.2-rc.5 ``agent.ts``: compares against ``session.request_context()``
        over ``(provider, model, contextWindow, systemPromptUpdate)``.
        """
        config = self._call_config()
        context_window, system_prompt_update = self._resolve_route_metadata(config.provider, config.model)
        request_context = RequestContext(
            provider=config.provider,
            model=config.model,
            contextWindow=context_window,
            systemPromptUpdate=system_prompt_update,
        )
        previous = self.session.request_context()
        if (
            previous is not None
            and previous.provider == request_context.provider
            and previous.model == request_context.model
            and previous.contextWindow == request_context.contextWindow
            and previous.systemPromptUpdate == request_context.systemPromptUpdate
        ):
            return
        self.session.append("request/context", request_context)

    def _resolve_route_metadata(self, provider: str, model: str) -> tuple[int | None, str | None]:
        """Read one route's declared context capacity and system-prompt update mode.

        :param provider: provider route.
        :param model: model id.
        :returns: ``(context_window, system_prompt_update)``.
        """
        resolve = getattr(self._llm, "resolve_model", None)
        if not callable(resolve):
            return None, None
        try:
            info = resolve(provider, model)
        except Exception:  # noqa: BLE001 - an unresolvable route only omits the fields
            _LOG.debug("request context: no model info for %s/%s", provider, model, exc_info=True)
            return None, None
        capacity = getattr(getattr(info, "context", None), "contextWindow", None)
        context_window = (
            capacity if isinstance(capacity, int) and not isinstance(capacity, bool) and capacity > 0 else None
        )
        spu = getattr(info, "systemPromptUpdate", None)
        system_prompt_update = spu if isinstance(spu, str) and spu else None
        return context_window, system_prompt_update

    def _resolve_context_window(self, provider: str, model: str) -> int | None:
        """Read one route's declared context capacity.

        :param provider: provider route.
        :param model: model id.
        :returns: the positive capacity the adapter declares, or ``None``.
        """
        context_window, _ = self._resolve_route_metadata(provider, model)
        return context_window

    def _write_system_message(self, turn: int, step: int, schemas: Sequence[Any]) -> str | None:
        """Log ``system/message`` when the assembled prompt changed.

        :param turn: owning turn.
        :param step: owning step.
        :param schemas: tool schemas offered to the model by this step.
        """
        text = self._assemble_prompt(schemas)
        if (
            self.session.surface.nodes
            and self.session.latest_system_text() is None
            and self.session.last_event_of("plugin:session-import") is not None
        ):
            # DSH requires a protected first surface node for system records.
            # Preserve a headless import's coordinates and send a leading prompt.
            return text or None
        if text == "" and self.session.head_system_text() is None:
            return None
        message = self._prompt.system_update(self.session, text)
        if message is None:
            return None
        self.session.append(
            "system/message",
            SystemMessageData(turn=turn, step=step, message=message),
            surface_op="append",
        )
        return None

    # -- model stream -----------------------------------------------------

    def _settle_aborted_stream(
        self,
        turn: int,
        step: int,
        config: LlmCallConfig,
        assembler: BlockAssembler,
        timed: Sequence[TimedStreamChunk],
    ) -> None:
        """Settle a cancelled model stream matching 0.2.2-rc.5 ``agent.ts:508-531``.

        When retainable visible text/reasoning blocks have arrived, commit an
        interrupted ``assistant/message`` onto the surface; otherwise record an
        ``assistant/attempt`` so the attempt stream stays auditable.
        """
        records = accumulate(list(timed))
        content = assembler.interrupted_blocks()
        if content:
            message = create_assistant_message(
                content,
                config.provider,
                config.model,
                assembler.replay_state,
            )
            self.session.append(
                "assistant/message",
                AssistantMessageData(
                    turn=turn,
                    step=step,
                    message=message,
                    stream=records,
                    usage=assembler.usage,
                    interrupted=True,
                ),
                surface_op="append",
            )
        else:
            self.session.append(
                "assistant/attempt",
                AssistantAttemptData(turn=turn, step=step, stream=records),
            )

    async def _stream(
        self, turn: int, step: int, schemas: Sequence[Any], *, supplemental_system: str | None = None
    ) -> _StreamOutcome:
        """Run one model call and settle it into a durable stream.

        :param turn: owning turn.
        :param step: owning step.
        :param schemas: tool schemas offered to the model.
        :returns: the settled stream outcome.
        :raises _Aborted: when the caller cancelled.
        :raises _StreamFailure: when the provider reported a failure.
        """
        config = self._call_config()
        request = GenerateOptions(
            provider=config.provider,
            model=config.model,
            system=supplemental_system,
            messages=[
                message.model_dump(mode="json", by_alias=True, exclude_none=True)
                for message in self.session.derive_messages()
            ],
            reasoningEffort=config.reasoningEffort,
            tools=list(schemas) if schemas else None,
            toolHistory=self.session.tool_history(),
            temperature=config.temperature,
            maxTokens=config.maxTokens,
            stop=config.stop,
            sessionId=self.session.id,
            signal=self._abort,
        )
        timed: list[TimedStreamChunk] = []
        assembler = BlockAssembler()
        saw_finish = False
        started_ms = now_ms()
        stream: AsyncIterator[Any] = self._llm.stream(request)
        stream_started = False
        try:
            self._check_aborted()
            self._active_chunks = timed
            self._emit_stream({"frame": "start", "turn": turn, "step": step})
            stream_started = True
            async for chunk in stream:
                self._check_aborted()
                timed.append(TimedStreamChunk(time=now_ms() - started_ms, chunk=chunk))
                assembler.push(chunk)
                frame = _chunk_frame(chunk)
                if frame is not None:
                    self._emit_stream(frame)
                if isinstance(chunk, FinishChunk):
                    saw_finish = True
            self._check_aborted()
        except _Aborted:
            await _aclose(stream)
            if stream_started:
                self._settle_aborted_stream(turn, step, config, assembler, timed)
            raise
        except Exception as error:  # noqa: BLE001 - provider failures become structured facts
            await _aclose(stream)
            if self._abort.is_set():
                if stream_started:
                    self._settle_aborted_stream(turn, step, config, assembler, timed)
                raise _Aborted() from error
            if stream_started:
                self.session.append(
                    "assistant/attempt",
                    AssistantAttemptData(turn=turn, step=step, stream=accumulate(timed)),
                )
            raise _StreamFailure(_failure_of(error)) from error
        finally:
            self._active_chunks = None
            if stream_started:
                self._emit_stream({"frame": "end", "turn": turn, "step": step})

        records = accumulate(timed)
        if not saw_finish:
            self.session.append(
                "assistant/attempt",
                AssistantAttemptData(turn=turn, step=step, stream=records),
            )
            raise _StreamFailure(
                LlmFailure(message="model stream ended without a finish chunk", code="LLM_ERROR")
            )
        finish = assembler.finish
        kind = getattr(finish, "kind", "error")
        if kind == "error":
            self.session.append(
                "assistant/attempt",
                AssistantAttemptData(turn=turn, step=step, stream=records),
            )
            raise _StreamFailure(finish.failure)
        if kind == "aborted":
            if self._abort.is_set():
                self._settle_aborted_stream(turn, step, config, assembler, timed)
            else:
                self.session.append(
                    "assistant/attempt",
                    AssistantAttemptData(turn=turn, step=step, stream=records),
                )
            raise _Aborted()
        return _StreamOutcome(
            blocks=assembler.blocks(),
            records=records,
            usage=assembler.usage,
            finish_kind=kind,
            replay_state=assembler.replay_state,
        )

    async def _sleep_abortable(self, seconds: float) -> None:
        """Wait for ``seconds`` unless the agent is aborted first.

        :param seconds: delay duration in seconds.
        :raises _Aborted: when cancellation arrives during the delay.
        """
        if seconds <= 0:
            self._check_aborted()
            return
        try:
            await asyncio.wait_for(self._abort.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            self._check_aborted()
            return
        raise _Aborted()

    # -- tools ------------------------------------------------------------

    def _is_call_concurrency_safe(self, call: ToolCallBlock) -> bool:
        """Check whether one tool call declares safe parallel execution."""
        resolver = getattr(self._tools, "resolve", None)
        if not callable(resolver):
            return False
        tool = resolver(call.name)
        if tool is None:
            return False
        checker = getattr(tool, "is_concurrency_safe", None)
        if not callable(checker):
            return False
        try:
            parsed = json.loads(call.arguments) if call.arguments.strip() else {}
        except ValueError:
            return False
        try:
            return bool(checker(parsed))
        except Exception:  # noqa: BLE001 - conservative fallback to sequential execution
            return False

    def _partition_tool_batches(
        self, calls: Sequence[ToolCallBlock]
    ) -> list[tuple[bool, list[ToolCallBlock]]]:
        """Group consecutive concurrency-safe tool calls into parallel batches."""
        batches: list[tuple[bool, list[ToolCallBlock]]] = []
        for call in calls:
            safe = self._is_call_concurrency_safe(call)
            if safe and batches and batches[-1][0]:
                batches[-1][1].append(call)
            else:
                batches.append((safe, [call]))
        return batches

    def _append_tool_result(
        self,
        turn: int,
        step: int,
        call: ToolCallBlock,
        call_seq: int,
        result: "ToolExecutionResult",
    ) -> bool:
        """Commit one ``tool/result`` event and return whether it concludes the turn."""
        content = list(result.content) if result.content else [TextBlock(text="(no output)")]
        message = create_tool_result_message(call.id, content, bool(result.isError))
        data = ToolResultData(turn=turn, step=step, message=message)
        if result.isError and result.error is not None:
            data.error = _error_payload(result.error, call.name)
        if result.meta is not None:
            data.meta = result.meta
        self.session.append(
            "tool/result",
            data,
            surface_op="append",
            source_event_seqs=[call_seq],
        )
        for context in result.additionalContexts or []:
            self.inbox.append("next-step", context)
        return bool(getattr(result, "concludesTurn", None))

    def _aborted_tool_result(self, *, before_dispatch: bool) -> ToolExecutionFailure:
        """Build the canonical aborted tool result for pairing repair."""
        label = "tool call aborted before dispatch" if before_dispatch else "tool call aborted"
        code = TOOL_ABORTED_BEFORE_DISPATCH if before_dispatch else TOOL_ABORTED
        return ToolExecutionFailure(
            error=ToolFailure(
                message=label,
                info=ToolErrorInfo(name="AbortError", code=code),
            ),
            content=[TextBlock(text=f"Error: {label}")],
        )

    async def _run_tools(self, turn: int, step: int, calls: Sequence[ToolCallBlock]) -> bool:
        """Execute requested tool calls and log their results.

        Consecutive concurrency-safe calls run in parallel via ``asyncio.gather``;
        unsafe calls run sequentially. If cancellation fires mid-step, every
        remaining call still records a paired aborted ``tool/result`` before
        ``_Aborted`` propagates, preserving the session log's tool-call pairing
        invariant.

        :param turn: owning turn.
        :param step: owning step.
        :param calls: tool calls the assistant message declared.
        :returns: whether a call concluded the turn.
        """
        concludes = False
        aborted = False
        for parallel, batch in self._partition_tool_batches(calls):
            if aborted or self._abort.is_set():
                aborted = True
                for call in batch:
                    call_event = self.session.append(
                        "tool/call",
                        ToolCallData(turn=turn, step=step, callId=call.id, name=call.name, arguments=call.arguments),
                    )
                    self._append_tool_result(
                        turn, step, call, call_event.seq, self._aborted_tool_result(before_dispatch=True)
                    )
                continue

            call_events = [
                self.session.append(
                    "tool/call",
                    ToolCallData(turn=turn, step=step, callId=call.id, name=call.name, arguments=call.arguments),
                )
                for call in batch
            ]
            max_parallel = max(1, int(getattr(self.config, "max_parallel_tools", 8) or 1))
            if parallel and len(batch) > 1 and max_parallel > 1:
                sem = asyncio.Semaphore(max_parallel)

                async def _run_bounded(one: ToolCallBlock) -> "ToolExecutionResult":
                    async with sem:
                        return await self._execute(one)

                results = await asyncio.gather(*(_run_bounded(call) for call in batch))
            elif len(batch) > 1:
                results = []
                for call in batch:
                    if self._abort.is_set():
                        results.append(self._aborted_tool_result(before_dispatch=True))
                        continue
                    results.append(await self._execute(call))
            else:
                results = [await self._execute(batch[0])]

            for call, call_event, result in zip(batch, call_events, results):
                if self._append_tool_result(turn, step, call, call_event.seq, result):
                    concludes = True
                if self._repeat_guard is not None:
                    reminder = self._repeat_guard.observe(
                        self.session.id,
                        call.name,
                        call.arguments,
                        is_error=bool(result.isError),
                    )
                    if reminder is not None:
                        self.inbox.append("next-step", reminder)
            if self._abort.is_set():
                aborted = True

        if aborted or self._abort.is_set():
            raise _Aborted()
        return concludes

    async def _execute(self, call: ToolCallBlock) -> "ToolExecutionResult":
        """Run one tool call, normalizing any escape into a failure result.

        :param call: the requested call.
        :returns: the execution result.
        """
        kwargs: dict[str, Any] = {
            "call_id": call.id,
            "name": call.name,
            "arguments": call.arguments,
            "session_id": self.session.id,
            "signal": self._abort,
        }
        session_cwd = self.session.header.cwd
        if session_cwd:
            try:
                params = inspect.signature(self._pipeline.execute).parameters
            except (TypeError, ValueError):
                params = {}
            if "cwd" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                kwargs["cwd"] = session_cwd
        try:
            return await self._pipeline.execute(**kwargs)
        except Exception as error:  # noqa: BLE001 - tool failures are data, not crashes
            return ToolExecutionFailure(
                error=ToolFailure(
                    message=str(error) or type(error).__name__,
                    info=ToolErrorInfo(
                        name=call.name,
                        code=error.code if isinstance(error, HarnessError) else "TOOL_ERROR",
                    ),
                ),
                content=[TextBlock(text=str(error) or type(error).__name__)],
            )

    # -- restore ----------------------------------------------------------

    def _restore_from_log(self) -> None:
        """Recover the last turn counter of a loaded session.

        Matches 0.2.2-rc.5 ``ReactLoopAgent``: ``_request_header_logged`` stays
        ``False`` so the first request after resume logs ``request/header`` with
        ``reason="resume"``.
        """
        for event in self.session.events:
            event_type = getattr(event, "type", None)
            if event_type in ("turn/start", "turn/end"):
                self._turn = max(self._turn, int(event.data.turn))


def _chunk_frame(chunk: Any) -> dict[str, Any] | None:
    """Project one stream chunk into a live stream frame.

    :param chunk: raw stream chunk.
    :returns: the frame dict, or ``None`` when the chunk has no live rendering.
    """
    if isinstance(chunk, TextDeltaChunk):
        return {"frame": "chunk", "index": chunk.index, "kind": "text", "text": chunk.text}
    if isinstance(chunk, ReasoningDeltaChunk):
        return {"frame": "chunk", "index": chunk.index, "kind": "reasoning", "text": chunk.text}
    if isinstance(chunk, ToolCallDeltaChunk):
        frame: dict[str, Any] = {
            "frame": "chunk",
            "index": chunk.index,
            "kind": "tool-call",
            "id": chunk.id,
            "argumentsDelta": chunk.argumentsDelta,
        }
        if chunk.name:
            frame["name"] = chunk.name
        return frame
    return None


def _failure_of(error: BaseException) -> LlmFailure:
    """Normalize any provider failure into the logged failure record.

    :param error: the raised failure.
    :returns: the serializable failure record.
    """
    if isinstance(error, HarnessError):
        details = error.details if isinstance(error.details, dict) else {}
        return LlmFailure(
            message=error.message,
            code=error.code,
            status=details.get("status"),
            providerRetryAfterMs=details.get("providerRetryAfterMs"),
            requestId=details.get("requestId"),
        )
    return LlmFailure(message=str(error) or type(error).__name__, code="LLM_ERROR")


def _error_payload(error: Any, tool_name: str) -> dict[str, Any]:
    """Project a tool failure into the flat ``tool/result`` error record.

    The logged field is the ``ToolErrorInfo`` shape (``name``/``code``/
    ``reason``), matching the TypeScript log's ``{ name, code }`` records.

    :param error: ``ToolFailure`` model or a plain mapping.
    :param tool_name: resolved tool name used when the record carries no info.
    :returns: a JSON-serializable error mapping.
    """
    info = getattr(error, "info", None)
    if info is not None:
        if hasattr(info, "model_dump"):
            return info.model_dump(mode="json", by_alias=True, exclude_none=True)
        return dict(info)
    if hasattr(error, "model_dump"):
        failure = error.model_dump(mode="json", by_alias=True, exclude_none=True)
        return {
            "name": tool_name,
            "code": "TOOL_ERROR",
            "reason": failure.get("message"),
        }
    return {"name": tool_name, "code": "TOOL_ERROR", "reason": str(error)}


async def _aclose(stream: AsyncIterator[Any]) -> None:
    """Close one async stream without masking the abort.

    :param stream: the running stream iterator.
    """
    close = getattr(stream, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception:  # noqa: BLE001 - the abort is the failure the caller reports
        _LOG.debug("closing the model stream failed", exc_info=True)
