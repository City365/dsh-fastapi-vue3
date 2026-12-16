"""Event-sourced session log: header, append, derived history, observers.

1:1 port of the ``Session`` half of ``packages/core/session/src/index.ts`` plus
``buildSessionHeader`` from ``validation.ts``. A session is an append-only log
of immutable :data:`~dsh.contracts.events.SessionEvent` records; every model
input is derived from that log, so a storage backend only has to persist the
records in order.

The header is storage metadata kept outside the log: format version, identity,
creation time, working directory, and lineage. It is never replayable
conversation state.

Example:
    >>> from dsh.core.session import Session, build_session_header
    >>> session = Session(build_session_header("s-1"))
    >>> session.last_seq
    -1
    >>> session.append("turn/start", TurnStartData(turn=0)).seq  # doctest: +SKIP
    0

Deviation:
    * No fork/seed marker machinery: construction never appends a
      ``session/end-seed`` marker, and ``inheritedEventCount`` /
      ``firstLiveSeq`` are not modeled. A ported session always owns its whole
      log.
    * Header synthesis happens in :func:`build_session_header` with the caller's
      clock instead of ``Date.now()``, so tests are deterministic; nothing in
      the port rewrites a header after creation.
    * ``eventAt``/``snapshotEvents`` return copies rather than frozen views, and
      there is no ``eventsSnapshot`` cache; derived history is recomputed per
      call instead of cached by surface generation.
    * Observer failures are logged and contained per listener, but the port
      runs no cordis emission machinery.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from dsh.contracts.brand import SESSION_FORMAT_VERSION
from dsh.contracts.errors import SessionNotFoundError
from dsh.contracts.events import (
    SURFACE_EVENT_TYPES,
    ApprovalAskedEvent,
    ApprovalDecidedEvent,
    ApprovalPolicyEvent,
    AssistantAttemptEvent,
    AssistantMessageEvent,
    CompactionEndEvent,
    CompactionPruneEvent,
    CompactionStartEvent,
    CompactionSummaryEvent,
    DeveloperMessageEvent,
    EndSeedEvent,
    EpochHeader,
    LlmRetryEvent,
    LlmRetryStartedEvent,
    GoalChangeEvent,
    WorkEvent,
    ImageOffloadEvent,
    PermissionPresetEvent,
    PluginRecordEvent,
    RequestContext,
    RequestContextEvent,
    RequestHeaderEvent,
    SandboxModeEvent,
    StepEndEvent,
    StepStartEvent,
    SystemMessageEvent,
    ToolCallEvent,
    ToolResultEvent,
    TurnEndEvent,
    AgentInboxSplicedEvent,
    TurnStartEvent,
    UserMessageEvent,
)
from dsh.contracts.llm import ToolHistory
from dsh.contracts.messages import Message, extract_text_content
from dsh.core.surface import SurfaceFold, validate_event_data
from dsh.core.tool_history import ToolHistoryProjection

_LOG = logging.getLogger(__name__)

__all__ = [
    "Session",
    "SessionHeader",
    "SessionNotFoundError",
    "SessionStore",
    "SessionSummary",
    "SessionSurface",
    "build_session_header",
    "now_ms",
]

_EVENT_CLASSES: dict[str, type[BaseModel]] = {
    "agent/inbox/spliced": AgentInboxSplicedEvent,
    "turn/start": TurnStartEvent,
    "turn/end": TurnEndEvent,
    "step/start": StepStartEvent,
    "step/end": StepEndEvent,
    "user/message": UserMessageEvent,
    "developer/message": DeveloperMessageEvent,
    "system/message": SystemMessageEvent,
    "assistant/message": AssistantMessageEvent,
    "assistant/attempt": AssistantAttemptEvent,
    "tool/call": ToolCallEvent,
    "tool/result": ToolResultEvent,
    "request/header": RequestHeaderEvent,
    "request/context": RequestContextEvent,
    "session/end-seed": EndSeedEvent,
    "compaction/start": CompactionStartEvent,
    "compaction/summary": CompactionSummaryEvent,
    "compaction/end": CompactionEndEvent,
    "compaction/prune": CompactionPruneEvent,
    "approval/asked": ApprovalAskedEvent,
    "approval/decided": ApprovalDecidedEvent,
    "approval/policy": ApprovalPolicyEvent,
    "sandbox/mode": SandboxModeEvent,
    "permission/preset": PermissionPresetEvent,
    "llm/retry": LlmRetryEvent,
    "llm/retry-started": LlmRetryStartedEvent,
    "goal/change": GoalChangeEvent,
    "tool/ptc-dispatch-start": WorkEvent,
    "tool/ptc-dispatch": WorkEvent,
    "job/registered": WorkEvent,
    "job/settled": WorkEvent,
    "deliverables/presented": WorkEvent,
    "tool-workflow/run-start": WorkEvent,
    "tool-workflow/run-end": WorkEvent,
    "tool-workflow/agent-start": WorkEvent,
    "tool-workflow/agent-end": WorkEvent,

    "image/offload": ImageOffloadEvent,
}


def now_ms() -> int:
    """Read the wall clock in Unix epoch milliseconds.

    :returns: the current time truncated to whole milliseconds.
    """
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionHeader:
    """Immutable, validated storage metadata for one session.

    :param version: logical session format version; only
        :data:`~dsh.contracts.brand.SESSION_FORMAT_VERSION` is accepted.
    :param id: session identity, mirrored by :attr:`Session.id`.
    :param createdAt: epoch milliseconds when the session was created.
    :param cwd: canonical absolute working directory, when the session has one.
    :param parentSession: direct creator of a subagent, or source of a sidebar.
    :param isSeeded: whether the log starts with a fork-inherited prefix.
    :param origin: coarse product classification of a non-ordinary session.
    :param delegationDepth: delegation depth, persisted so a restart keeps it.
    :param agentPreset: agent preset the session's agent was composed from.
    :param title: port extension shown by the session list.
    """

    version: int = SESSION_FORMAT_VERSION
    id: str = ""
    createdAt: int = 0
    cwd: str | None = None
    parentSession: str | None = None
    isSeeded: bool = False
    origin: str | None = None
    delegationDepth: int | None = None
    agentPreset: str | None = None
    title: str | None = None
    titleSource: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Project the header into its lossless camelCase JSON form.

        :returns: a JSON-serializable mapping with absent fields omitted.
        """
        record: dict[str, Any] = {
            "version": self.version,
            "id": self.id,
            "createdAt": self.createdAt,
            "isSeeded": self.isSeeded,
        }
        optional = {
            "cwd": self.cwd,
            "parentSession": self.parentSession,
            "origin": self.origin,
            "delegationDepth": self.delegationDepth,
            "agentPreset": self.agentPreset,
            "title": self.title,
            "titleSource": self.titleSource,
        }
        for key, value in optional.items():
            if value is not None:
                record[key] = value
        return record

    @classmethod
    def from_dict(cls, record: dict[str, Any]) -> SessionHeader:
        """Validate one decoded header record.

        :param record: decoded ``header.json`` content.
        :returns: the validated header.
        :raises ValueError: when the record is not a plain object or the version
            is not the one this build reads.
        """
        if not isinstance(record, dict):
            raise ValueError("session header is not a plain JSON record")
        version = record.get("version")
        if version != SESSION_FORMAT_VERSION:
            raise ValueError(f"session header version must be {SESSION_FORMAT_VERSION}, got {version!r}")
        session_id = record.get("id")
        if not isinstance(session_id, str) or session_id == "":
            raise ValueError("session header id must be a non-empty string")
        created_at = record.get("createdAt")
        if not isinstance(created_at, int) or isinstance(created_at, bool) or created_at < 0:
            raise ValueError("session header createdAt must be a non-negative integer")
        origin = record.get("origin")
        if origin is not None and origin not in ("subagent", "side"):
            raise ValueError('session header origin must be "subagent" or "side"')
        return cls(
            version=version,
            id=session_id,
            createdAt=created_at,
            cwd=record.get("cwd"),
            parentSession=record.get("parentSession"),
            isSeeded=bool(record.get("isSeeded", False)),
            origin=origin,
            delegationDepth=record.get("delegationDepth"),
            agentPreset=record.get("agentPreset"),
            title=record.get("title"),
            titleSource=record.get("titleSource"),
        )


def build_session_header(
    session_id: str,
    meta: dict[str, Any] | None = None,
    *,
    title: str | None = None,
    clock: Callable[[], int] = now_ms,
) -> SessionHeader:
    """Build the header of a new session.

    :param session_id: identity of the new session; generated when empty.
    :param meta: caller-supplied storage fields in camelCase (``cwd``,
        ``parentSession``, ``createdAt``, ``isSeeded``, ``origin``,
        ``delegationDepth``, ``agentPreset``, ``title``).
    :param title: display title; overrides ``meta["title"]`` when given.
    :param clock: epoch-millisecond clock used when ``createdAt`` is absent.
    :returns: a fresh, unvalidated header.
    """
    values = dict(meta or {})
    if title is not None:
        values["title"] = title
    if not session_id:
        session_id = str(uuid.uuid4())
    return SessionHeader(
        version=SESSION_FORMAT_VERSION,
        id=session_id,
        createdAt=int(values.get("createdAt") or clock()),
        cwd=values.get("cwd"),
        parentSession=values.get("parentSession"),
        isSeeded=bool(values.get("isSeeded", False)),
        origin=values.get("origin"),
        delegationDepth=values.get("delegationDepth"),
        agentPreset=values.get("agentPreset"),
        title=values.get("title"),
        titleSource=values.get("titleSource"),
    )


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------


class SessionSurface:
    """Detached snapshot of a session's ordered surface.

    :param nodes: model-visible surface sequences, in surface order.
    :param replace_generation: monotonic count of committed positional
        replacements; a consumer compares it across an asynchronous operation to
        learn whether its priced surface is still the one in force.
    """

    __slots__ = ("nodes", "replace_generation")

    def __init__(self, nodes: Sequence[int], replace_generation: int) -> None:
        self.nodes = list(nodes)
        self.replace_generation = replace_generation

    @property
    def content_generation(self) -> int:
        """Monotonic count of committed replacements (mirrors ``surface.contentGeneration``)."""
        return self.replace_generation

    def __repr__(self) -> str:
        return f"SessionSurface(nodes={self.nodes!r}, replace_generation={self.replace_generation})"


class Session:
    """An append-only, event-sourced conversation.

    :param header: validated storage metadata.
    :param events: replay seed, in contiguous sequence order.
    :raises ValueError: when a seed event is out of order or violates the
        surface contract.
    """

    def __init__(self, header: SessionHeader, events: Iterable[BaseModel] = ()) -> None:
        self.header = header
        self._log: list[BaseModel] = []
        self._fold = SurfaceFold()
        self._tool_history = ToolHistoryProjection()
        self._listeners: list[Callable[[BaseModel], None]] = []
        for event in events:
            self._fold.apply(event)
            self._tool_history.apply(event)
            self._log.append(event)

    # -- identity ---------------------------------------------------------

    @property
    def id(self) -> str:
        """The session identity carried by the header.

        :returns: the session id.
        """
        return self.header.id

    @property
    def events(self) -> list[BaseModel]:
        """The complete committed log.

        :returns: a fresh list of immutable events in sequence order.
        """
        return list(self._log)

    @property
    def last_seq(self) -> int:
        """The last committed sequence number.

        :returns: the final ``seq``, or ``-1`` when the log is empty.
        """
        return len(self._log) - 1

    def event_at(self, seq: int) -> BaseModel | None:
        """Return the event stored at one exact sequence.

        :param seq: event position.
        :returns: the event, or ``None`` when the log does not contain it.
        """
        if 0 <= seq < len(self._log):
            return self._log[seq]
        return None

    def surface_nodes(self) -> list[int]:
        """Current model-visible surface sequences.

        :returns: sequences of message-producing events in surface order.
        """
        return self._fold.nodes

    @property
    def surface(self) -> SessionSurface:
        """The ordered surface, including its replacement generation.

        :returns: a detached surface snapshot.
        """
        return SessionSurface(nodes=self._fold.nodes, replace_generation=self._fold.replace_generation)

    # -- append -----------------------------------------------------------

    def append(
        self,
        type: str,
        data: BaseModel | dict[str, Any],
        *,
        surface_op: str | Any = "append",
        source_event_seqs: Sequence[int] | None = None,
        ignorable: bool = False,
        time: int | None = None,
    ) -> BaseModel:
        """Append one validated event at ``last_seq + 1``.

        :param type: event type tag, such as ``"turn/start"``.
        :param data: event payload; dumped to lossless JSON before it is stored.
        :param surface_op: ``"append"`` or a ``ReplaceSurfaceOp`` range.
        :param source_event_seqs: earlier sequences this event derives from.
        :param ignorable: mark the record safely skippable by older readers.
        :param time: optional explicit epoch-ms timestamp (preserves original timeline on fork/seed).
        :returns: the committed event with its assigned ``seq`` and ``time``.
        :raises ValueError: when the type is unknown, the payload violates its
            event contract, or the surface transition is invalid.
        """
        event_class = _EVENT_CLASSES.get(type)
        if event_class is None:
            if not type.startswith("plugin:"):
                raise ValueError(f"unrecognized session event type {type!r}")
            event_class = PluginRecordEvent
        payload = _payload_dict(data)
        validate_event_data(type, payload)
        fields: dict[str, Any] = {
            "type": type,
            "seq": len(self._log),
            "time": int(time) if time is not None else now_ms(),
            "data": payload,
        }
        if type in SURFACE_EVENT_TYPES:
            fields["surfaceOp"] = _surface_op_payload(surface_op, type)
            if source_event_seqs:
                fields["sourceEventSeqs"] = [int(seq) for seq in source_event_seqs]
        elif surface_op != "append" or source_event_seqs:
            raise ValueError(f'session event "{type}" is not surface-eligible and cannot carry surface metadata')
        if ignorable:
            fields["ignorable"] = True
        event = event_class(**fields)
        self._fold.apply(event)
        self._tool_history.apply(event)
        self._log.append(event)
        self._notify(event)
        return event

    # -- projection -------------------------------------------------------

    def derive_messages(self) -> list[Message]:
        """Derive the model-visible message history from the surface.

        :returns: messages in surface order, excluding shadowed nodes and
            empty-content system/developer/assistant messages.
        """
        return self._fold.derive_messages()

    def head_system_text(self) -> str | None:
        """Read the rendered text of the system prompt at the surface head.

        :returns: the head system text, or ``None`` when the head is not a
            system message.
        """
        for seq in self._fold.nodes:
            event = self._log[seq]
            if getattr(event, "type", None) != "system/message":
                continue
            message = getattr(event.data, "message", None)
            if message is None:
                return None
            return extract_text_content(list(message.content))
        return None

    def latest_system_text(self) -> str | None:
        """Read the rendered text of the most recent system prompt on the surface.

        :returns: the latest committed system text, or ``None`` when none exists.
        """
        for seq in reversed(self._fold.nodes):
            event = self._log[seq]
            if getattr(event, "type", None) != "system/message":
                continue
            message = getattr(event.data, "message", None)
            if message is None or not getattr(message, "content", None):
                continue
            return extract_text_content(list(message.content))
        return None

    def last_event_of(self, event_type: str) -> BaseModel | None:
        """Find the most recent event of one type.

        :param event_type: event type tag to match.
        :returns: the last matching event, or ``None``.
        """
        for event in reversed(self._log):
            if getattr(event, "type", None) == event_type:
                return event
        return None

    def has_direct_input(self) -> bool:
        """Only passive context may intervene between a human and an interactive tool."""
        for event in reversed(self._log):
            if event.type == "turn/end":
                return False
            if event.type != "user/message":
                continue
            kind = event.data.source.kind
            if kind not in ("agent-instructions", "session-reference", "runtime-context", "time-context",
                            "skill-catalog", "ptc-mode", "compact-checkpoint"):
                return kind == "user"
        return False

    def derive_event_message(self, event: BaseModel) -> Message | None:
        """Project one event into the message it derives to.

        :param event: any session event from this log.
        :returns: the derived message, or ``None`` when the event produces none.
        """
        return self._fold.project(event)

    def request_header(self) -> EpochHeader | None:
        """Read the header in force after the log's last ``request/header``.

        :returns: the folded header, or ``None`` before the first header event.
        """
        event = self.last_event_of("request/header")
        if event is None:
            return None
        header = getattr(event.data, "header", None)
        return header if isinstance(header, EpochHeader) else None

    def request_context(self) -> RequestContext | None:
        """Read the metadata in force after the log's last ``request/context``.

        :returns: the folded request context, or ``None`` before the first context event.
        """
        event = self.last_event_of("request/context")
        if event is None:
            return None
        data = getattr(event, "data", None)
        if isinstance(data, RequestContext):
            return data
        if isinstance(data, dict):
            return RequestContext.model_validate(data)
        return None

    def tool_history(self) -> ToolHistory:
        """Return historical tool declarations and updates matching 0.2.2-rc.5 ``Session.toolHistory()``.

        :returns: :class:`~dsh.contracts.llm.ToolHistory` carrying ``tools`` and ``updates``.
        """
        return self._tool_history.snapshot()

    def tool_activity(self) -> list[dict[str, Any]]:
        """List the model-visible tool calls and results across the current surface."""
        history: list[dict[str, Any]] = []
        for seq in self._fold.nodes:
            event = self._log[seq]
            event_type = getattr(event, "type", None)
            if event_type == "assistant/message":
                for block in event.data.message.content:
                    if getattr(block, "type", None) == "tool-call":
                        history.append(
                            {
                                "kind": "call",
                                "seq": seq,
                                "callId": block.id,
                                "name": block.name,
                                "arguments": block.arguments,
                            }
                        )
            elif event_type == "tool/result":
                source = event.data.message.source
                history.append(
                    {
                        "kind": "result",
                        "seq": seq,
                        "callId": getattr(source, "callId", event.data.message.toolCallId),
                        "isError": bool(getattr(event.data.message, "isError", False)),
                    }
                )
        return history

    # -- observers --------------------------------------------------------

    def subscribe(self, listener: Callable[[BaseModel], None]) -> Callable[[], None]:
        """Register one committed-event observer.

        :param listener: called with each committed event, in order.
        :returns: a disposer that removes this listener.
        """
        self._listeners.append(listener)

        def unsubscribe() -> None:
            try:
                self._listeners.remove(listener)
            except ValueError:
                return

        return unsubscribe

    def _notify(self, event: BaseModel) -> None:
        """Publish one committed event to every registered observer.

        :param event: the committed event.
        """
        for listener in tuple(self._listeners):
            try:
                listener(event)
            except Exception:  # noqa: BLE001 - observer failures are contained per listener
                _LOG.exception("session observer failed for event %s", getattr(event, "seq", None))


def _payload_dict(data: BaseModel | dict[str, Any]) -> dict[str, Any]:
    """Snapshot one event payload as lossless JSON.

    :param data: typed payload model or an already-decoded mapping.
    :returns: a detached mapping suitable for revalidation.
    :raises TypeError: when the value is neither a model nor a mapping.
    """
    if isinstance(data, BaseModel):
        return data.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(data, dict):
        return dict(data)
    raise TypeError(f"session event payload must be a model or a mapping, got {type(data).__name__}")


def _surface_op_payload(surface_op: str | Any, event_type: str) -> Any:
    """Validate one surface operation marker for storage.

    :param surface_op: ``"append"`` or a replacement range.
    :param event_type: owning event type, for diagnostics.
    :returns: the marker in a form the event contract accepts.
    :raises ValueError: when the marker is neither shape.
    """
    if surface_op == "append":
        return "append"
    if isinstance(surface_op, dict):
        return surface_op
    if getattr(surface_op, "op", None) == "replace":
        return surface_op
    raise ValueError(f'session event "{event_type}" carries an invalid surfaceOp')


# ---------------------------------------------------------------------------
# Store contract
# ---------------------------------------------------------------------------


class SessionSummary(BaseModel):
    """One session-list entry.

    Fields keep the TypeScript wire names so the list endpoint and the stored
    ``header.json`` line up without a translation table.
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    id: str
    title: str | None = None
    createdAt: int
    updatedAt: int
    cwd: str | None = None
    turnCount: int = 0
    eventCount: int = 0
    model: str | None = None
    origin: str | None = None
    parentSession: str | None = None


@runtime_checkable
class SessionStore(Protocol):
    """Durable session storage contract shared by the loop and the HTTP layer."""

    def create(
        self,
        *,
        cwd: str | None = None,
        model: str = "deepseek-chat",
        title: str | None = None,
        header_meta: dict[str, Any] | None = None,
        initial_events: Sequence[BaseModel] = (),
        selected_route: dict[str, str] | None = None,
    ) -> Session:
        """Create and store a fresh session.

        :param cwd: working directory recorded in the header.
        :param model: model identifier shown by the session list.
        :param title: display title.
        :param header_meta: additional header fields in camelCase.
        :param selected_route: local model selection, excluded from portable JSONL.
        :param initial_events: a complete validated event prefix to publish with the header.
        :returns: the created session.
        """

    def open(self, session_id: str) -> Session | None:
        """Load one stored session.

        :param session_id: identity to load.
        :returns: the session, or ``None`` when it is absent.
        """

    def get(self, session_id: str) -> Session:
        """Load one stored session or fail.

        :param session_id: identity to load.
        :returns: the session.
        :raises SessionNotFoundError: when the session is absent.
        """

    def list(self, *, limit: int = 50, offset: int = 0) -> list[SessionSummary]:
        """List stored sessions, newest first.

        :param limit: maximum number of entries.
        :param offset: number of entries to skip.
        :returns: matching summaries.
        """

    def delete(self, session_id: str) -> None:
        """Remove one stored session.

        :param session_id: identity to remove.
        :raises SessionNotFoundError: when the session is absent.
        """

    def export_jsonl(self, session_id: str) -> str:
        """Export one stored session as JSONL text.

        :param session_id: identity to export.
        :returns: the physical log text.
        """
