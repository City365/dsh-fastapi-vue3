"""Ordered surface over the append-only session event log.

1:1 port of the folding half of ``packages/core/session/src/surface.ts``: the
append-only log stays the source of truth, and the surface is the ordered view
of the events that produce LLM messages. Each message-producing event declares
how it joined the surface through ``surfaceOp``:

* ``"append"`` — the node entered at its own log position;
* ``{"op": "replace", "startSeq": s, "endSeq": e}`` — the node shadows the
  current surface range ``[s, e]``; the shadowed nodes leave the model history.

``derive_messages()`` projects the surviving nodes into ``Message`` objects, so
a compaction replacement removes the summarized range from model input while
the log keeps every original event readable.

Example:
    >>> from dsh.core.surface import fold_surface
    >>> fold_surface(events).nodes  # doctest: +SKIP
    [0, 3, 4]

Deviation:
    * Plugin message projections (``SessionMessageProjection`` /
      ``@messageProjection``) are not implemented; plugin records never change
      existing message content, so the fold keeps no ``projectedMessages`` map.
    * ``SessionSurface.replaceGeneration`` / ``contentGeneration`` counters are
      not exposed; the port rebuilds derived history per call instead of caching
      by generation.
    * Non-surface events read from storage may carry the contract default
      ``surfaceOp="append"`` because :class:`dsh.contracts.events._SurfaceEvent`
      declares that default; the fold only rejects a marker on event types that
      cannot be surface-eligible.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from dsh.contracts.events import KNOWN_EVENT_TYPES, SURFACE_EVENT_TYPES, ReplaceSurfaceOp
from dsh.contracts.messages import ImageBlock, Message

__all__ = [
    "Replacement",
    "SurfaceError",
    "SurfaceFold",
    "SurfaceFoldResult",
    "derive_event_message",
    "derive_messages",
    "fold_surface",
    "is_surface_eligible",
    "is_surface_event",
    "validate_event_data",
    "validate_surface_metadata",
]


class SurfaceError(ValueError):
    """A surface transition violates the canonical session contract."""


# ---------------------------------------------------------------------------
# Eligibility
# ---------------------------------------------------------------------------


def is_surface_eligible(event_type: str) -> bool:
    """Whether an event type can join the model-visible surface.

    :param event_type: event type tag, such as ``"user/message"``.
    :returns: ``True`` for one of the five message-producing types.
    """
    return event_type in SURFACE_EVENT_TYPES


def is_surface_event(event: BaseModel) -> bool:
    """Whether an event is surface-eligible and carries its required marker.

    :param event: candidate event.
    :returns: ``True`` when both the type and the marker identify a surface event.
    """
    if not is_surface_eligible(str(getattr(event, "type", ""))):
        return False
    return getattr(event, "surfaceOp", None) is not None


# ---------------------------------------------------------------------------
# Payload validation (validateSessionEventData)
# ---------------------------------------------------------------------------


def _is_record(value: Any) -> bool:
    """Whether a JSON value is an object rather than an array or scalar.

    :param value: candidate JSON value.
    :returns: ``True`` for a plain mapping.
    """
    return isinstance(value, dict)


def _is_event_seq(value: Any) -> bool:
    """Whether a value is a non-negative, non-boolean integer sequence.

    :param value: candidate sequence number.
    :returns: ``True`` when the value is a valid event position.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def validate_event_data(event_type: str, data: dict[str, Any]) -> None:
    """Reject noncanonical payload combinations an append must never log.

    This mirrors ``validateSessionEventData`` in the TypeScript source: it
    inspects only the locally related fields (developer role and tool-change
    blocks, request-header empty fields, tool-result failure consistency).

    :param event_type: event type tag being appended.
    :param data: lossless JSON payload of the event.
    :raises SurfaceError: when the payload contradicts its event type.
    """
    subject = f'session event "{event_type}"'
    if is_surface_eligible(event_type) and _is_record(data):
        message = data if event_type == "user/message" else data.get("message")
        if _is_record(message):
            is_developer_event = event_type == "developer/message"
            if is_developer_event != (message.get("role") == "developer"):
                raise SurfaceError(f"{subject} developer/message and developer role must occur together")
            content = message.get("content")
            if message.get("role") != "developer" and isinstance(content, list) and any(
                _is_record(block) and block.get("type") in ("tool-addition", "tool-removal")
                for block in content
            ):
                raise SurfaceError(f"{subject} tool-change blocks require developer role")
            if is_developer_event and isinstance(content, list):
                has_additions = False
                for block in content:
                    if not _is_record(block) or block.get("type") not in ("tool-addition", "tool-removal"):
                        continue
                    tool_name = block.get("toolName")
                    if not isinstance(tool_name, str) or tool_name == "":
                        raise SurfaceError(f"{subject} {block.get('type')} requires a nonempty toolName")
                    if block.get("type") == "tool-addition":
                        has_additions = True
                        if "tool" in block:
                            raise SurfaceError(f"{subject} tool-addition must omit inline tool definitions")
                if has_additions != _is_event_seq(data.get("headerSeq")):
                    raise SurfaceError(f"{subject} requires headerSeq exactly when tool additions are present")
    if event_type == "request/header":
        if not _is_record(data):
            raise SurfaceError(f"{subject} data must be an object")
        header = data.get("header")
        if not _is_record(header):
            raise SurfaceError(f"{subject} header must be an object")
        if "system" in header:
            raise SurfaceError(f"{subject} must omit header.system; use system/message")
        tools = header.get("tools")
        if isinstance(tools, list) and len(tools) == 0:
            raise SurfaceError(f"{subject} must omit empty tools")
        defaults = header.get("adapterDefaults")
        if _is_record(defaults) and len(defaults) == 0:
            raise SurfaceError(f"{subject} must omit empty adapterDefaults")
    elif event_type == "tool/result":
        if not _is_record(data):
            raise SurfaceError(f"{subject} data must be an object")
        if "error" not in data or data.get("error") is None:
            return
        message = data.get("message")
        if not _is_record(message) or message.get("isError") is not True:
            raise SurfaceError(f"{subject} error requires message.isError === true")


# ---------------------------------------------------------------------------
# Surface metadata (marker shape and cited sources)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Replace:
    """One validated positional replacement marker."""

    start_seq: int
    end_seq: int


@dataclass(frozen=True)
class _Plan:
    """One validated surface transition that has not mutated fold state yet."""

    kind: str
    """``"append"``, ``"replace"``, or ``"noop"`` for a log-only event."""
    seq: int
    """Sequence of the event the plan belongs to."""
    replacement: "Replacement | None" = None
    """Replacement metadata for a ``"replace"`` plan."""
    start_index: int = -1
    """Current surface index the replaced range starts at."""
    end_index: int = -1
    """Current surface index the replaced range ends at."""


def _replace_op_of(value: Any, event_type: str) -> _Replace:
    """Validate one replacement marker.

    :param value: the raw ``surfaceOp`` value.
    :param event_type: owning event type, for diagnostics.
    :returns: the validated replacement range.
    :raises SurfaceError: when the marker is not the exact replacement shape.
    """
    if isinstance(value, ReplaceSurfaceOp):
        start_seq, end_seq = value.startSeq, value.endSeq
    elif _is_record(value):
        if set(value) != {"op", "startSeq", "endSeq"} or value.get("op") != "replace":
            raise SurfaceError(f'session event "{event_type}" carries an invalid replace surfaceOp')
        start_seq, end_seq = value.get("startSeq"), value.get("endSeq")
    else:
        raise SurfaceError(f'session event "{event_type}" carries an invalid surfaceOp')
    if not _is_event_seq(start_seq) or not _is_event_seq(end_seq):
        raise SurfaceError(f'session event "{event_type}" carries an invalid replace surfaceOp')
    return _Replace(start_seq=start_seq, end_seq=end_seq)


def validate_surface_metadata(event: BaseModel) -> str | _Replace | None:
    """Validate one event's surface metadata in isolation.

    :param event: candidate event carrying ``type``/``seq``/``surfaceOp``.
    :returns: ``"append"``, a :class:`_Replace` range, or ``None`` for a log-only event.
    :raises SurfaceError: when metadata contradicts the event type.
    """
    event_type = str(getattr(event, "type", ""))
    seq = getattr(event, "seq", None)
    raw_op = getattr(event, "surfaceOp", None)
    raw_sources = getattr(event, "sourceEventSeqs", None)
    if not is_surface_eligible(event_type):
        unknown_ignorable = event_type not in KNOWN_EVENT_TYPES and getattr(event, "ignorable", None) is True
        if unknown_ignorable:
            return None
        if raw_op is not None:
            raise SurfaceError(
                f'session event "{event_type}" is not surface-eligible and cannot carry surfaceOp'
            )
        if raw_sources is not None:
            raise SurfaceError(
                f'session event "{event_type}" is not surface-eligible and cannot carry sourceEventSeqs'
            )
        return None
    if raw_op is None:
        raise SurfaceError(f'session event "{event_type}" is surface-eligible and requires a surfaceOp marker')
    if raw_op == "append":
        operation: str | _Replace = "append"
    else:
        operation = _replace_op_of(raw_op, event_type)
    if isinstance(operation, _Replace) and (operation.start_seq >= seq or operation.end_seq >= seq):
        raise SurfaceError(
            f"surface replace at seq {seq}: startSeq and endSeq must reference earlier events"
        )
    _validate_source_refs(event, ())
    return operation


def _validate_source_refs(event: BaseModel, shadowed: Sequence[int]) -> set[int]:
    """Validate cited source-event sequences against earlier events.

    :param event: candidate surface event.
    :param shadowed: surface sequences the replacement shadows.
    :returns: the cited source set.
    :raises SurfaceError: on duplicates, non-earlier cites, or uncovered nodes.
    """
    event_type = str(getattr(event, "type", ""))
    seq = getattr(event, "seq", 0)
    raw = getattr(event, "sourceEventSeqs", None)
    if event_type == "assistant/message" and raw is not None:
        raise SurfaceError("assistant/message embeds its source stream and cannot carry sourceEventSeqs")
    sources: set[int] = set()
    if raw is not None:
        if not isinstance(raw, (list, tuple)):
            raise SurfaceError(f"sourceEventSeqs on event at seq {seq} must be an array when present")
        if len(raw) == 0:
            raise SurfaceError("sourceEventSeqs must not be empty")
        for source in raw:
            if not _is_event_seq(source):
                raise SurfaceError(
                    f'session event "{event_type}" sourceEventSeqs must densely contain non-negative integers'
                )
            if source >= seq:
                raise SurfaceError(f"sourceEventSeqs must reference earlier events: {source} >= current seq {seq}")
            if source in sources:
                raise SurfaceError("sourceEventSeqs must not contain duplicates")
            sources.add(source)
    missing = [item for item in shadowed if item not in sources]
    if missing:
        raise SurfaceError(
            "surface replace: sourceEventSeqs must include every shadowed surface node; "
            f"missing {', '.join(str(item) for item in missing)}"
        )
    return sources


# ---------------------------------------------------------------------------
# Message projection
# ---------------------------------------------------------------------------


def derive_event_message(event: BaseModel, projected: dict[int, Message] | None = None) -> Message | None:
    """Project one event into the LLM message it derives to.

    Only message-producing events derive history: turn/step boundaries, failed
    attempts, request headers, and errors are trace data. An empty-content
    system, developer, or assistant message retains its surface position
    without adding a wire message.

    :param event: event to project.
    :param projected: optional plugin projections keyed by original sequence.
    :returns: the derived message, or ``None`` when the event produces none.
    """
    if projected is not None:
        override = projected.get(getattr(event, "seq", -1))
        if override is not None:
            return override
    event_type = str(getattr(event, "type", ""))
    data = getattr(event, "data", None)
    if event_type == "user/message":
        return data  # type: ignore[return-value]
    if event_type in ("system/message", "developer/message", "assistant/message"):
        message = getattr(data, "message", None)
        if message is None or not getattr(message, "content", None):
            return None
        return message  # type: ignore[return-value]
    if event_type == "tool/result":
        return getattr(data, "message", None)  # type: ignore[return-value]
    return None


def derive_messages(events: Sequence[BaseModel]) -> list[Message]:
    """Project a whole event log into the model-visible message history.

    :param events: session events in contiguous sequence order.
    :returns: derived messages in surface order.
    """
    fold = SurfaceFold()
    for event in events:
        fold.apply(event)
    return fold.derive_messages()


# ---------------------------------------------------------------------------
# Folding
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Replacement:
    """One replacement operation observed while folding a surface."""

    seq: int
    """Sequence of the event that replaced the prior range."""
    start: int
    """Declared inclusive start sequence of the replaced range."""
    end: int
    """Declared inclusive end sequence of the replaced range."""
    shadowed_seqs: tuple[int, ...]
    """Surface entries actually removed, in surface order."""


@dataclass(frozen=True)
class SurfaceFoldResult:
    """Complete result of replaying the surface operations in a session log."""

    nodes: list[int]
    """Current surface event sequences in model-visible order."""
    replacements: list[Replacement]
    """Replacement operations in event order."""


@dataclass
class SurfaceFold:
    """Incremental ordered surface that validates each append before commit.

    An invalid candidate raises before any state changes, so a refused append
    never leaves the fold and the log disagreeing.
    """

    _nodes: list[int] = field(default_factory=list)
    _last_seq: int = -1
    _replacements: list[Replacement] = field(default_factory=list)
    _log: list[BaseModel] = field(default_factory=list)
    _replace_generation: int = 0
    _offloaded_images: dict[int, set[int]] = field(default_factory=dict)

    @property
    def nodes(self) -> list[int]:
        """Current surface sequences in model-visible order.

        :returns: a copy of the ordered surface node list.
        """
        return list(self._nodes)

    @property
    def replace_generation(self) -> int:
        """How many positional replacements this fold has committed.

        Consumers compare it across an asynchronous operation to learn whether the
        surface they priced is still the surface in force.

        :returns: the monotonic replacement count.
        """
        return self._replace_generation

    @property
    def last_seq(self) -> int:
        """The last sequence this fold has consumed.

        :returns: the last consumed sequence, or ``-1`` before any event.
        """
        return self._last_seq

    def validate_next(self, event: BaseModel) -> None:
        """Validate one candidate against the committed surface without changing it.

        :param event: candidate that has not entered the log.
        :raises SurfaceError: when the candidate cannot join the surface.
        """
        self._plan(event)

    def apply(self, event: BaseModel) -> Replacement | None:
        """Validate and commit one event at the next sequence number.

        :param event: candidate event whose ``seq`` must be ``last_seq + 1``.
        :returns: replacement metadata when the event shadowed a range.
        :raises SurfaceError: when the candidate violates the surface contract.
        """
        plan = self._plan(event)
        self._commit(plan, event)
        return plan.replacement if plan.kind == "replace" else None

    def _plan(self, event: BaseModel) -> _Plan:
        """Validate one candidate and prepare its atomic transition.

        :param event: candidate event.
        :returns: the validated transition to commit.
        :raises SurfaceError: when validation fails.
        """
        seq = getattr(event, "seq", None)
        expected = self._last_seq + 1
        if seq != expected:
            raise SurfaceError(f"session event seq {seq} is not contiguous; expected {expected}")
        operation = validate_surface_metadata(event)
        if event.type == "image/offload":
            for target in event.data.targets:
                source = self._lookup(target.seq)
                message = derive_event_message(source) if source is not None else None
                images = sum(isinstance(block, ImageBlock) for block in message.content) if message else 0
                if any(type(index) is not int or not 0 <= index < images for index in target.imageIndexes):
                    raise SurfaceError(f"image/offload has an invalid image index at seq {target.seq}")
        if operation is None:
            return _Plan(kind="noop", seq=seq)
        if operation == "append":
            return _Plan(kind="append", seq=seq)
        start_index = self._nodes.index(operation.start_seq) if operation.start_seq in self._nodes else -1
        if start_index == -1:
            raise SurfaceError(f"surface replace: start seq {operation.start_seq} not found in surface")
        end_index = self._nodes.index(operation.end_seq) if operation.end_seq in self._nodes else -1
        if end_index == -1:
            raise SurfaceError(f"surface replace: end seq {operation.end_seq} not found in surface")
        if start_index > end_index:
            raise SurfaceError(
                f"surface replace: start seq {operation.start_seq} (index {start_index}) "
                f"is after end seq {operation.end_seq} (index {end_index})"
            )
        shadowed = tuple(self._nodes[start_index : end_index + 1])
        _validate_source_refs(event, shadowed)
        _assert_tool_result_rewrite(event, shadowed, self._lookup)
        _assert_system_head_rewrite(event, self._nodes, start_index, shadowed, self._lookup)
        replacement = Replacement(
            seq=seq,
            start=operation.start_seq,
            end=operation.end_seq,
            shadowed_seqs=shadowed,
        )
        return _Plan(kind="replace", seq=seq, replacement=replacement, start_index=start_index, end_index=end_index)

    def _lookup(self, seq: int) -> BaseModel | None:
        """Resolve one already-consumed event by sequence.

        :param seq: sequence to resolve.
        :returns: the committed event, or ``None`` when the fold has not seen it.
        """
        if 0 <= seq < len(self._log):
            return self._log[seq]
        return None

    def project(self, event: BaseModel) -> Message | None:
        """Apply durable image omissions without changing the stored attachment."""
        seq = event.seq
        message = derive_event_message(event)
        indexes = self._offloaded_images.get(seq)
        if message is not None and indexes:
            image_index = 0
            content = []
            for block in message.content:
                if isinstance(block, ImageBlock):
                    if image_index in indexes:
                        block = block.model_copy(update={"offloaded": True})
                    image_index += 1
                content.append(block)
            message = message.model_copy(update={"content": content})
        return message

    def derive_messages(self) -> list[Message]:
        """Project the current surface into model-visible messages.

        :returns: messages in surface order.
        """
        messages: list[Message] = []
        for seq in self._nodes:
            message = self.project(self._log[seq])
            if message is not None:
                messages.append(message)
        return messages

    def _commit(self, plan: _Plan, event: BaseModel) -> None:
        """Commit one validated transition.

        :param plan: validated transition produced by :meth:`_plan`.
        :param event: the event the plan belongs to.
        """
        self._log.append(event)
        if event.type == "image/offload":
            for target in event.data.targets:
                self._offloaded_images.setdefault(target.seq, set()).update(target.imageIndexes)
        if plan.kind == "append":
            self._nodes.append(plan.seq)
        elif plan.kind == "replace" and plan.replacement is not None:
            self._nodes[plan.start_index : plan.end_index + 1] = [plan.seq]
            self._replacements.append(plan.replacement)
            self._replace_generation += 1
        self._last_seq = plan.seq


def _assert_tool_result_rewrite(
    event: BaseModel, shadowed: Sequence[int], read: Any
) -> None:
    """Restrict a tool-result replacement to one current result's content.

    :param event: candidate replacement event.
    :param shadowed: surface sequences the replacement shadows.
    :param read: resolver for already-committed events.
    :raises SurfaceError: when the replacement rewrites anything but content.
    """
    if str(getattr(event, "type", "")) != "tool/result":
        return
    if len(shadowed) != 1:
        raise SurfaceError("tool/result surface replacement must rewrite exactly one current node")
    for original_seq in shadowed:
        original = read(original_seq)
        if original is None:
            return
        if str(getattr(original, "type", "")) != "tool/result":
            raise SurfaceError("tool/result surface replacement must target a current tool/result")
        original_rest = _data_dict(original)
        replacement_rest = _data_dict(event)
        original_rest["message"] = {**_as_dict(original_rest.get("message")), "content": None}
        replacement_rest["message"] = {**_as_dict(replacement_rest.get("message")), "content": None}
        if original_rest != replacement_rest:
            raise SurfaceError("tool/result surface replacement may change only content")


def _assert_system_head_rewrite(
    event: BaseModel,
    nodes: Sequence[int],
    start_index: int,
    shadowed: Sequence[int],
    read: Any,
) -> None:
    """Protect the system prompt at surface node 0.

    :param event: candidate replacement event.
    :param nodes: current surface sequences.
    :param start_index: index the replacement starts at.
    :param shadowed: surface sequences the replacement shadows.
    :param read: resolver for already-committed events.
    :raises SurfaceError: when a range covering a system head is not a system rewrite.
    """
    if start_index != 0 or not nodes:
        return
    head = read(nodes[0])
    if head is None or str(getattr(head, "type", "")) != "system/message":
        return
    if str(getattr(event, "type", "")) != "system/message" or len(shadowed) != 1:
        raise SurfaceError(
            "surface replace: node 0 holds the system prompt and may be rewritten only "
            "by a system/message over exactly that node"
        )


def _as_dict(value: Any) -> dict[str, Any]:
    """Read a payload value as a mapping.

    :param value: any JSON value.
    :returns: the value when it is a mapping, else an empty mapping.
    """
    return value if isinstance(value, dict) else {}


def _data_dict(event: BaseModel) -> dict[str, Any]:
    """Read one event payload as a lossless JSON mapping.

    :param event: event whose payload is read.
    :returns: the payload as a plain mapping.
    """
    data = getattr(event, "data", None)
    if isinstance(data, BaseModel):
        return data.model_dump(mode="json", by_alias=True, exclude_none=True)
    return _as_dict(data)


def fold_surface(events: Sequence[BaseModel]) -> SurfaceFoldResult:
    """Replay a complete event log through the canonical surface fold.

    :param events: session events in contiguous sequence order.
    :returns: current surface sequences and replacement history.
    :raises SurfaceError: when an event violates surface metadata, source
        attribution, or replacement rules.
    """
    nodes: list[int] = []
    replacements: list[Replacement] = []
    for index, event in enumerate(events):
        seq = getattr(event, "seq", None)
        if seq != index:
            raise SurfaceError(f"session event seq {seq} is not contiguous; expected {index}")
        operation = validate_surface_metadata(event)
        if operation is None:
            continue
        if operation == "append":
            nodes.append(seq)
            continue
        start_index = nodes.index(operation.start_seq) if operation.start_seq in nodes else -1
        if start_index == -1:
            raise SurfaceError(f"surface replace: start seq {operation.start_seq} not found in surface")
        end_index = nodes.index(operation.end_seq) if operation.end_seq in nodes else -1
        if end_index == -1:
            raise SurfaceError(f"surface replace: end seq {operation.end_seq} not found in surface")
        if start_index > end_index:
            raise SurfaceError(
                f"surface replace: start seq {operation.start_seq} (index {start_index}) "
                f"is after end seq {operation.end_seq} (index {end_index})"
            )
        shadowed = tuple(nodes[start_index : end_index + 1])
        _validate_source_refs(event, shadowed)
        read = events.__getitem__
        _assert_tool_result_rewrite(event, shadowed, read)
        _assert_system_head_rewrite(event, nodes, start_index, shadowed, read)
        nodes[start_index : end_index + 1] = [seq]
        replacements.append(
            Replacement(seq=seq, start=operation.start_seq, end=operation.end_seq, shadowed_seqs=shadowed)
        )
    return SurfaceFoldResult(nodes=nodes, replacements=replacements)
