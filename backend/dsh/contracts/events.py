"""The append-only session event log vocabulary.

1:1 port of ``SessionEventMap`` / ``SessionEvent`` / ``SurfaceOp`` from
``packages/core/session/src/types.ts``.

Every event is lossless JSON, sequence numbers stay contiguous, and the
``ignorable`` marker governs whether an unrecognized event type may be skipped.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field

from .brand import SessionSeq, SESSION_FORMAT_VERSION
from .llm import AssistantStreamRecord, LlmFailure, TokenUsage, ToolSchema
from .messages import (
    AssistantMessage,
    CompactCheckpointSource,
    DeveloperMessage,
    Message,
    SystemMessage,
    ToolResultMessage,
    UserMessage,
)


class _Open(BaseModel):
    """Base for merge-extensible payloads: unknown fields are preserved."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)


# ---------------------------------------------------------------------------
# Turn and step reasons
# ---------------------------------------------------------------------------


class CompletedTurnEnd(_Open):
    """The turn finished normally."""

    kind: Literal["completed"] = "completed"


class AbortedTurnEnd(_Open):
    """A cancellation request interrupted the live turn."""

    kind: Literal["aborted"] = "aborted"
    reason: dict[str, Any] = Field(default_factory=lambda: {"kind": "user"})


class BlockedTurnEnd(_Open):
    """The turn was blocked before work started."""

    kind: Literal["blocked"] = "blocked"


class ErrorTurnEnd(_Open):
    """The turn failed with structured provider facts."""

    kind: Literal["error"] = "error"
    error: LlmFailure


class MaxTokensTurnEnd(_Open):
    """At least one step reached its output-token ceiling."""

    kind: Literal["max-tokens"] = "max-tokens"


class InterruptedTurnEnd(_Open):
    """A crash-orphaned turn was closed after the fact."""

    kind: Literal["interrupted"] = "interrupted"


class ForkedTurnEnd(_Open):
    """Fork-seed construction closed a turn still open at the fork boundary."""

    kind: Literal["forked"] = "forked"


TurnEndReason = Annotated[
    Union[
        CompletedTurnEnd,
        AbortedTurnEnd,
        BlockedTurnEnd,
        ErrorTurnEnd,
        MaxTokensTurnEnd,
        InterruptedTurnEnd,
        ForkedTurnEnd,
    ],
    Field(discriminator="kind"),
]
"""Why a turn ended."""


# ---------------------------------------------------------------------------
# Request header / context
# ---------------------------------------------------------------------------


class EpochHeader(_Open):
    """Logged request state outside derived history: call config and tools."""

    config: dict[str, Any] = Field(default_factory=dict)
    adapterDefaults: dict[str, Any] | None = None
    tools: list[ToolSchema] | None = None


class RequestContext(_Open):
    """Registration-bound metadata for one resolved model route."""

    provider: str
    model: str
    contextWindow: int | None = None
    systemPromptUpdate: str | None = None


# ---------------------------------------------------------------------------
# Surface placement
# ---------------------------------------------------------------------------


class ReplaceSurfaceOp(_Open):
    """Replaces surface nodes from ``startSeq`` through ``endSeq``."""

    op: Literal["replace"] = "replace"
    startSeq: int
    endSeq: int


SurfaceOp = Union[Literal["append"], ReplaceSurfaceOp]
"""How a message-producing event entered the ordered surface."""


# ---------------------------------------------------------------------------
# Event payloads
# ---------------------------------------------------------------------------


class TurnStartData(_Open):
    """Payload of ``turn/start``."""

    turn: int


class TurnEndData(_Open):
    """Payload of ``turn/end``."""

    turn: int
    reason: TurnEndReason


class StepStartData(_Open):
    """Payload of ``step/start``."""

    turn: int
    step: int


class StepEndData(_Open):
    """Payload of ``step/end``."""

    turn: int
    step: int


class DeveloperMessageData(_Open):
    """Payload of ``developer/message``."""

    turn: int
    step: int
    message: DeveloperMessage
    headerSeq: int | None = None


class SystemMessageData(_Open):
    """Payload of ``system/message``."""

    turn: int
    step: int
    message: SystemMessage


class AssistantMessageData(_Open):
    """Payload of ``assistant/message``."""

    turn: int
    step: int
    message: AssistantMessage
    stream: list[AssistantStreamRecord] = Field(default_factory=list)
    usage: TokenUsage | None = None
    interrupted: Literal[True] | None = None


class AssistantAttemptData(_Open):
    """Payload of ``assistant/attempt``."""

    turn: int
    step: int
    stream: list[AssistantStreamRecord] = Field(default_factory=list)


class ToolCallData(_Open):
    """Payload of ``tool/call``."""

    turn: int
    step: int
    callId: str
    name: str
    arguments: str


class ToolResultData(_Open):
    """Payload of ``tool/result``."""

    turn: int
    step: int
    message: ToolResultMessage
    error: dict[str, Any] | None = None
    meta: Any = None


class RequestHeaderData(_Open):
    """Payload of ``request/header``."""

    header: EpochHeader
    reason: Literal["initial", "resume", "change", "series"] = "initial"
    startsSeries: Literal[True] | None = None


class EndSeedData(_Open):
    """Payload of ``session/end-seed``."""

    inherited: Literal[True] | None = None


# ---------------------------------------------------------------------------
# Compaction payloads (non-surface, log-only)
# ---------------------------------------------------------------------------


class CompactionStartData(_Open):
    """Payload of ``compaction/start``.

    Holds the compaction lock until the matching ``compaction/end``. A ``turn``
    of ``None`` identifies a standalone manual transaction between turns.
    """

    compactionId: str
    sourceCommandId: str | None = None
    turn: int | None = None


class CompactionSummaryData(_Open):
    """Payload of ``compaction/summary``.

    Records the completed summary, the range it replaces, and the exact envelope
    of the summarizing call. The replacement itself is the immediately following
    ``user/message`` event; that adjacency is contractual.
    """

    compactionId: str
    sourceCommandId: str | None = None
    summary: list[dict[str, Any]] = Field(default_factory=list)
    rawOutput: list[dict[str, Any]] | None = None
    llmStreamCall: bool | None = None
    shadowedRange: dict[str, int]
    shadowedSeqs: list[int]
    shadowedTokenCount: int
    provider: str
    model: str
    maxTokens: int | None = None
    usage: dict[str, Any] | None = None


class CompactionEndData(_Open):
    """Payload of ``compaction/end``.

    Releases the lock. ``error`` records an unsuccessful attempt as text.
    """

    compactionId: str
    sourceCommandId: str | None = None
    turn: int | None = None
    error: str | None = None


class CompactionPruneData(_Open):
    """Payload of ``compaction/prune``.

    The shadow price of one model-free prune replacement: the heuristic token
    price of the exact replaced range. The replacement must be appended right
    after this event.
    """

    shadowedRange: dict[str, int]
    shadowedSeqs: list[int]
    shadowedTokenCount: int


# ---------------------------------------------------------------------------
# Approval & sandbox policy payloads (non-surface, log-only)
# ---------------------------------------------------------------------------

ApprovalOutcome = Literal["allowed-once", "rejected", "cancelled", "unavailable"]
"""Closed approval outcomes matching ``@deepseek-ai/dsh-user-approval``."""

ApprovalPolicy = Literal["ask", "never"]
"""Per-session approval policy matching ``@deepseek-ai/dsh-user-approval``."""

SandboxMode = Literal["read-only", "workspace-write", "danger-full-access"]
"""Per-session file sandbox mode matching ``@deepseek-ai/dsh-sandbox``."""


class ApprovalAskedData(_Open):
    """Payload of ``approval/asked`` (log-only audit, turn-enclosed)."""

    id: str
    toolName: str
    callId: str | None = None
    reason: str | None = None


class ApprovalDecidedData(_Open):
    """Payload of ``approval/decided`` (log-only audit, pairs with ``approval/asked``)."""

    id: str
    outcome: ApprovalOutcome


class ApprovalPolicyData(_Open):
    """Payload of ``approval/policy`` (log-only session override)."""

    policy: ApprovalPolicy
    source: Literal["delegation"] | None = None


class SandboxModeData(_Open):
    """Payload of ``sandbox/mode`` (log-only session override)."""

    mode: SandboxMode
    source: Literal["delegation"] | None = None


class PermissionPresetData(_Open):
    """Payload of ``permission/preset`` (log-only durable user intent)."""

    preset: str


# ---------------------------------------------------------------------------
# LLM retry audit payloads (non-surface, log-only; 1:1 dsh-llm-retry)
# ---------------------------------------------------------------------------


class LlmRetryData(_Open):
    """Durable payload recorded before one provider-routed model-request retry wait."""

    retryId: str
    turn: int
    step: int
    provider: str
    mode: Literal["normal", "always"] = "normal"
    policyKey: str
    retry: int
    maxRetries: int | None = None
    delayMs: int | float
    failure: LlmFailure


class LlmRetryStartedData(_Open):
    """Durable transition recorded after one retry delay completes."""

    retryId: str
    turn: int
    step: int
    retry: int


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


class _Event(BaseModel):
    """Shared fields of every immutable log entry."""

    model_config = ConfigDict(extra="allow", populate_by_name=True, frozen=True)

    seq: int
    time: int
    ignorable: Literal[True] | None = None


class _SurfaceEvent(_Event):
    """A message-producing event carrying its required surface operation."""

    surfaceOp: SurfaceOp = "append"
    sourceEventSeqs: list[int] | None = None


class TurnStartEvent(_Event):
    """Opens turn ``turn`` before the loop claims queued input."""

    type: Literal["turn/start"] = "turn/start"
    data: TurnStartData


class TurnEndEvent(_Event):
    """Closes turn ``turn`` with the reason that ended it."""

    type: Literal["turn/end"] = "turn/end"
    data: TurnEndData


class StepStartEvent(_Event):
    """Opens step ``step`` of turn ``turn``."""

    type: Literal["step/start"] = "step/start"
    data: StepStartData


class StepEndEvent(_Event):
    """Closes step ``step`` of turn ``turn``."""

    type: Literal["step/end"] = "step/end"
    data: StepEndData


class UserMessageEvent(_SurfaceEvent):
    """A user-role message on the model-visible surface."""

    type: Literal["user/message"] = "user/message"
    data: UserMessage


class DeveloperMessageEvent(_SurfaceEvent):
    """An incremental agent session change admitted at the named turn and step."""

    type: Literal["developer/message"] = "developer/message"
    data: DeveloperMessageData


class SystemMessageEvent(_SurfaceEvent):
    """System instructions and notices on the model-visible surface."""

    type: Literal["system/message"] = "system/message"
    data: SystemMessageData


class AssistantMessageEvent(_SurfaceEvent):
    """Assembled assistant message for one step, with its exact stream."""

    type: Literal["assistant/message"] = "assistant/message"
    data: AssistantMessageData


class AssistantAttemptEvent(_Event):
    """One model attempt that committed no surface message."""

    type: Literal["assistant/attempt"] = "assistant/attempt"
    data: AssistantAttemptData


class ToolCallEvent(_Event):
    """The model requested one tool invocation."""

    type: Literal["tool/call"] = "tool/call"
    data: ToolCallData


class ToolResultEvent(_SurfaceEvent):
    """A completed tool call's model-facing result."""

    type: Literal["tool/result"] = "tool/result"
    data: ToolResultData


class RequestHeaderEvent(_Event):
    """Full header for the next request, appended inside its step."""

    type: Literal["request/header"] = "request/header"
    data: RequestHeaderData


class RequestContextEvent(_Event):
    """Route metadata for the next request."""

    type: Literal["request/context"] = "request/context"
    data: RequestContext


class EndSeedEvent(_Event):
    """Separates inherited or restored history from later lifecycle-owned work."""

    type: Literal["session/end-seed"] = "session/end-seed"
    data: EndSeedData


class CompactionStartEvent(_Event):
    """Opens one compaction transaction and holds its lock."""

    type: Literal["compaction/start"] = "compaction/start"
    data: CompactionStartData


class CompactionSummaryEvent(_Event):
    """Records one completed compaction summary and its shadowed range."""

    type: Literal["compaction/summary"] = "compaction/summary"
    data: CompactionSummaryData


class CompactionEndEvent(_Event):
    """Closes one compaction transaction, with the failure text when it failed."""

    type: Literal["compaction/end"] = "compaction/end"
    data: CompactionEndData


class CompactionPruneEvent(_Event):
    """Records the shadow price of one model-free prune replacement."""

    type: Literal["compaction/prune"] = "compaction/prune"
    data: CompactionPruneData


class ApprovalAskedEvent(_Event):
    """Records an approval question put to the answerer chain (log-only)."""

    type: Literal["approval/asked"] = "approval/asked"
    data: ApprovalAskedData


class ApprovalDecidedEvent(_Event):
    """Records the closed outcome of a prior ``approval/asked`` (log-only)."""

    type: Literal["approval/decided"] = "approval/decided"
    data: ApprovalDecidedData


class ApprovalPolicyEvent(_Event):
    """Records a session-level approval policy switch (log-only)."""

    type: Literal["approval/policy"] = "approval/policy"
    data: ApprovalPolicyData


class SandboxModeEvent(_Event):
    """Records a session-level sandbox mode switch (log-only)."""

    type: Literal["sandbox/mode"] = "sandbox/mode"
    data: SandboxModeData


class PermissionPresetEvent(_Event):
    """Records a session-level permission preset selection (log-only)."""

    type: Literal["permission/preset"] = "permission/preset"
    data: PermissionPresetData


class LlmRetryEvent(_Event):
    """Durable, non-surface record of one scheduled model-request retry."""

    type: Literal["llm/retry"] = "llm/retry"
    data: LlmRetryData


class LlmRetryStartedEvent(_Event):
    """Durable transition recorded after a retry wait completes before the next attempt."""

    type: Literal["llm/retry-started"] = "llm/retry-started"
    data: LlmRetryStartedData


class WorkEvent(_Event):
    """Non-surface facts owned by jobs, workflows and deliverables."""

    type: Literal[
        "tool/ptc-dispatch-start", "tool/ptc-dispatch",
        "job/registered", "job/settled", "deliverables/presented",
        "tool-workflow/run-start", "tool-workflow/run-end",
        "tool-workflow/agent-start", "tool-workflow/agent-end",
    ]
    data: dict[str, Any]


class GoalChangeEvent(_Event):
    """Durable goal revision in the alpha.3 session format."""

    type: Literal["goal/change"] = "goal/change"
    data: dict[str, Any]


class PluginRecordEvent(_Event):
    """An experimental plugin record outside the core event map."""

    type: str = "plugin:unknown"
    data: dict[str, Any] = Field(default_factory=dict)


class IgnorableEvent(_Event):
    """An unrecognized optional event marked ``ignorable: true``.

    Mirrors TS ``SessionEventMap`` reader rules: unknown events without
    ``ignorable: true`` fail closed, while optional extension events marked
    ``ignorable: true`` preserve their raw record without breaking replay.
    """

    type: str
    data: Any = None
    ignorable: Literal[True] = True


class AgentInboxSplicedData(_Open):
    """Payload of ``agent/inbox/spliced`` (durable queue mutation)."""

    target: Literal["next-turn", "next-step"]
    start: int = 0
    removedCount: int | None = None
    inserted: list[UserMessage] = Field(default_factory=list)
    outcome: Literal["canceled"] | None = None
    discardedClaimIds: list[str] | None = None


class ImageOffloadTarget(_Open):
    seq: int = Field(ge=0, strict=True)
    imageIndexes: list[int]


class ImageOffloadData(_Open):
    targets: list[ImageOffloadTarget]


class ImageOffloadEvent(_Event):
    """Mark image inputs omitted from later model requests while preserving their bytes."""

    type: Literal["image/offload"] = "image/offload"
    data: ImageOffloadData


class AgentInboxSplicedEvent(_Event):
    """Durable, non-surface mutation of one agent inbox list."""

    type: Literal["agent/inbox/spliced"] = "agent/inbox/spliced"
    data: AgentInboxSplicedData


SessionEvent = Annotated[
    Union[
        AgentInboxSplicedEvent,
        ImageOffloadEvent,
        TurnStartEvent,
        TurnEndEvent,
        StepStartEvent,
        StepEndEvent,
        UserMessageEvent,
        DeveloperMessageEvent,
        SystemMessageEvent,
        AssistantMessageEvent,
        AssistantAttemptEvent,
        ToolCallEvent,
        ToolResultEvent,
        RequestHeaderEvent,
        RequestContextEvent,
        EndSeedEvent,
        CompactionStartEvent,
        CompactionSummaryEvent,
        CompactionEndEvent,
        CompactionPruneEvent,
        ApprovalAskedEvent,
        ApprovalDecidedEvent,
        ApprovalPolicyEvent,
        SandboxModeEvent,
        PermissionPresetEvent,
        LlmRetryEvent,
        LlmRetryStartedEvent,
        GoalChangeEvent,
        WorkEvent,
    ],
    Field(discriminator="type"),
]
"""Any recognized durable session event."""

SURFACE_EVENT_TYPES: frozenset[str] = frozenset(
    {"system/message", "developer/message", "user/message", "assistant/message", "tool/result"}
)
"""Event types whose events produce LLM messages."""

KNOWN_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "agent/inbox/spliced",
        "image/offload",
        "turn/start",
        "turn/end",
        "step/start",
        "step/end",
        "user/message",
        "developer/message",
        "system/message",
        "assistant/message",
        "assistant/attempt",
        "tool/call",
        "tool/result",
        "request/header",
        "request/context",
        "session/end-seed",
        "compaction/start",
        "compaction/summary",
        "compaction/end",
        "compaction/prune",
        "approval/asked",
        "approval/decided",
        "approval/policy",
        "sandbox/mode",
        "permission/preset",
        "llm/retry",
        "llm/retry-started",
        "goal/change",
        "tool/ptc-dispatch-start", "tool/ptc-dispatch",
        "job/registered",
        "job/settled",
        "deliverables/presented",
        "tool-workflow/run-start",
        "tool-workflow/run-end",
        "tool-workflow/agent-start",
        "tool-workflow/agent-end",

    }
)
"""Every core event type; plugin records use the ``plugin:`` prefix."""


def parse_event(raw: dict[str, Any]) -> BaseModel:
    """Validate one raw log record into a typed event.

    :param raw: a decoded JSON object read from storage or the wire.
    :returns: the matching event model.
    :raises ValueError: for an unrecognized required event type.
    """
    event_type = raw.get("type")
    references = raw.get("sourceEventSeqs")
    if event_type in SURFACE_EVENT_TYPES and isinstance(references, list) and any(
        isinstance(ref, list) for ref in references
    ):
        # Native V4 JSONL compacts runs of source sequences to [first, last].
        seq = raw.get("seq")
        expanded: list[int] = []
        previous = -1
        for ref in references:
            if isinstance(ref, list) and len(ref) == 2:
                first, last = ref
            else:
                first = last = ref
            if not (
                type(first) is int and type(last) is int and type(seq) is int
                and previous < first <= last < seq
            ):
                raise ValueError("invalid packed sourceEventSeqs range")
            expanded.extend(range(first, last + 1))
            previous = last
        raw = {**raw, "sourceEventSeqs": expanded}
    if isinstance(event_type, str) and event_type.startswith("plugin:"):
        return PluginRecordEvent.model_validate(raw)
    if event_type not in KNOWN_EVENT_TYPES:
        if raw.get("ignorable") is True and isinstance(event_type, str) and event_type:
            return IgnorableEvent.model_validate(raw)
        raise ValueError(
            f"unrecognized required session event type {event_type!r}; refusing to reconstruct"
        )
    from pydantic import TypeAdapter

    return TypeAdapter(SessionEvent).validate_python(raw)


def dumps_event(event: BaseModel) -> dict[str, Any]:
    """Serialize one event to its lossless JSON object form.

    Matches DeepSeek Harness 0.2.2-rc.5 v4 wire/log contract: optional fields
    that are ``None`` are omitted, except ``compaction/start`` and
    ``compaction/end`` whose ``data.turn`` is a required ``number | null``
    (``null`` marks standalone idle-maintenance compaction).

    :param event: a validated event model.
    :returns: a JSON-serializable dict compliant with v4 format validation.
    """
    payload = event.model_dump(mode="json", exclude_none=True, by_alias=True)
    event_type = payload.get("type")
    if event_type in ("compaction/start", "compaction/end"):
        data = payload.get("data")
        if isinstance(data, dict) and "turn" not in data:
            data["turn"] = None
    return payload


__all__ = [
    "ApprovalAskedData",
    "ApprovalAskedEvent",
    "ApprovalDecidedData",
    "ApprovalDecidedEvent",
    "ApprovalOutcome",
    "ApprovalPolicy",
    "ApprovalPolicyData",
    "ApprovalPolicyEvent",
    "AssistantAttemptEvent",
    "AssistantMessageEvent",
    "CompactCheckpointSource",
    "CompactionEndData",
    "CompactionEndEvent",
    "CompactionPruneData",
    "CompactionPruneEvent",
    "CompactionStartData",
    "CompactionStartEvent",
    "CompactionSummaryData",
    "CompactionSummaryEvent",
    "EpochHeader",
    "KNOWN_EVENT_TYPES",
    "LlmRetryData",
    "LlmRetryEvent",
    "LlmRetryStartedData",
    "LlmRetryStartedEvent",
    "PermissionPresetData",
    "PermissionPresetEvent",
    "RequestContext",
    "RequestContextEvent",
    "RequestHeaderEvent",
    "SESSION_FORMAT_VERSION",
    "SURFACE_EVENT_TYPES",
    "SandboxMode",
    "SandboxModeData",
    "SandboxModeEvent",
    "SessionEvent",
    "SessionSeq",
    "StepEndEvent",
    "StepStartEvent",
    "SystemMessageEvent",
    "ToolCallEvent",
    "ToolResultEvent",
    "TurnEndEvent",
    "TurnEndReason",
    "TurnStartEvent",
    "UserMessageEvent",
    "DeveloperMessageEvent",
    "EndSeedEvent",
    "IgnorableEvent",
    "PluginRecordEvent",
    "Message",
    "dumps_event",
    "parse_event",
]
