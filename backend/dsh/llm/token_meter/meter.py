"""Replay-aware token meter for request and surface pressure.

Port of ``packages/llm/token-meter/src/{index,measurement-projection,surface-fold,route-pricing}.ts``
in the shape ``docs/05-COMPACTION-AND-USAGE.md`` §1.3 fixes.

The replay is the authority for two things at once: the priced surface (which
nodes are model-visible after every ``replace``) and the anchor of the latest
assistant settlement (which provider usage may be reused as a baseline).

Deviation: the TypeScript service keeps two rebuildable caches plus a durable
measurement projection, so a measurement is O(new events) after the first read.
This port rebuilds both from the head on every call, which costs O(log) per
measurement but removes the checkpoint, generation, and cache-repair paths.
Attachment projection is not ported either: no registered route declares image
pricing, so :func:`price_surface` keeps the fixed heuristic and rejects a pricing
argument instead of silently mispricing a request.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from pydantic import BaseModel

from ...contracts.llm import TokenUsage
from ...core.surface import derive_event_message, is_surface_event
from .estimate import ROLE_OVERHEAD, estimate_content, estimate_message, estimate_tools_tokens
from .types import ContextPressure, TokenMeasurement, TokenMeasurementBaseline, TokenSurfaceNode

__all__ = [
    "TokenMeter",
    "canonical_header",
    "header_equals",
    "price_surface",
    "usage_tokens",
]


# ---------------------------------------------------------------------------
# Internal replay state
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Node:
    """One priced surface node retained by the replay."""

    seq: int
    heuristic_tokens: int


@dataclass(frozen=True, slots=True)
class _Anchor:
    """The latest assistant settlement and the state it was measured against."""

    header: dict[str, Any] | None
    nodes: tuple[_Node, ...]
    assistant_tokens: int
    usage: TokenUsage | None


@dataclass(frozen=True, slots=True)
class _Replay:
    """Everything one replay yields."""

    surface: tuple[_Node, ...]
    header: dict[str, Any] | None
    anchor: _Anchor | None


@dataclass(frozen=True, slots=True)
class _Plan:
    """One validated surface transition that has not mutated the surface yet."""

    tokens: int
    delta_tokens: int
    node: _Node
    append: bool
    start: int = -1
    end: int = -1


# ---------------------------------------------------------------------------
# Request-header canonicalization
# ---------------------------------------------------------------------------


def _as_mapping(value: Any) -> dict[str, Any]:
    """Project one header-like value onto a plain mapping.

    :param value: an ``EpochHeader`` model, a mapping, or ``None``.
    :returns: the plain mapping; ``{}`` for ``None``.
    """
    if value is None:
        return {}
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def canonical_header(header: Any) -> dict[str, Any] | None:
    """Reduce one request envelope to the fields that decide route identity.

    Mirrors ``canonicalHeader``: the call config, adapter-materialized defaults
    that are actually set, and non-empty tools. Empty and absent forms collapse
    to the same canonical value so a headerless estimate stays comparable.

    :param header: logged or proposed envelope; ``None`` before any request.
    :returns: the canonical mapping, or ``None`` for ``None``.
    """
    if header is None:
        return None
    data = _as_mapping(header)
    config = data.get("config")
    canonical: dict[str, Any] = {
        "config": {key: value for key, value in dict(config or {}).items() if value is not None}
    }
    defaults = data.get("adapterDefaults")
    if isinstance(defaults, Mapping) and (
        defaults.get("reasoningEffort") is True or defaults.get("maxTokens") is True
    ):
        canonical["adapterDefaults"] = dict(defaults)
    tools = data.get("tools")
    if tools:
        canonical["tools"] = list(tools)
    return canonical


def header_equals(left: dict[str, Any] | None, right: dict[str, Any] | None) -> bool:
    """Compare two canonical envelopes.

    :param left: one canonical envelope, or ``None``.
    :param right: the other, or ``None``.
    :returns: whether both name the same route, defaults, and tools.
    """
    return left == right


# ---------------------------------------------------------------------------
# Usage accounting
# ---------------------------------------------------------------------------


def usage_tokens(usage: TokenUsage | Mapping[str, Any] | None) -> int:
    """Sum the disjoint provider usage buckets, excluding reasoning output.

    :param usage: provider usage record or its mapping form.
    :returns: prompt-side and output tokens together; 0 for ``None``.
    """
    if usage is None:
        return 0
    data = usage if isinstance(usage, Mapping) else usage.model_dump()

    def bucket(name: str) -> int:
        value = data.get(name)
        return value if isinstance(value, int) else 0

    return bucket("inputTokens") + bucket("cacheReadTokens") + bucket("cacheWriteTokens") + bucket("outputTokens")


# ---------------------------------------------------------------------------
# Surface pricing
# ---------------------------------------------------------------------------


def price_surface(
    nodes: Sequence[_Node],
    pricing: Any | None = None,
    file_text: Any | None = None,
) -> tuple[list[TokenSurfaceNode], int]:
    """Price one ordered surface for the measured route.

    A route that declares no image pricing keeps the fixed heuristic for every
    node, which is the DeepSeek case; ``tokens`` therefore equals
    ``heuristic_tokens`` there. ``pricing`` and ``file_text`` remain in the
    signature because the TypeScript meter prices image and file projections
    through them.

    :param nodes: the replay's current or snapshotted surface, in surface order.
    :param pricing: the routed model's image pricing, or ``None`` to keep the
        fixed heuristic.
    :param file_text: the request-time file handle projection, or ``None``.
    :returns: detached public nodes and their total.
    :raises NotImplementedError: when a caller supplies attachment pricing; the
        port has no route that declares it yet.
    """
    if pricing is not None or file_text is not None:
        raise NotImplementedError(
            "token meter: attachment projection pricing is not ported; "
            "every registered route uses the fixed heuristic"
        )
    surface_tokens = 0
    public: list[TokenSurfaceNode] = []
    for node in nodes:
        surface_tokens += node.heuristic_tokens
        public.append(
            TokenSurfaceNode(seq=node.seq, tokens=node.heuristic_tokens, heuristic_tokens=node.heuristic_tokens)
        )
    return public, surface_tokens


def _node_for(seq: int, message: Any) -> _Node:
    """Price one surface event's derived message.

    :param seq: durable sequence number of the surface event.
    :param message: the message the event derives, or ``None``.
    :returns: the priced node.
    """
    return _Node(seq=seq, heuristic_tokens=0 if message is None else estimate_message(message))


def _plan_surface_tokens(nodes: Sequence[_Node], event: Any) -> _Plan:
    """Validate and price one surface event without mutating the surface.

    :param nodes: the priced surface preceding this event, in surface order.
    :param event: the surface event to place.
    :returns: the transition for :func:`_commit_surface_tokens`.
    :raises ValueError: when a replacement names a range absent from ``nodes``;
        committed logs are surface-validated at append time, so an unresolvable
        range means the log is corrupt and must fail loud.
    """
    node = _node_for(event.seq, derive_event_message(event))
    op = getattr(event, "surfaceOp", "append")
    if isinstance(op, str):
        return _Plan(tokens=node.heuristic_tokens, delta_tokens=node.heuristic_tokens, node=node, append=True)
    start_seq = op.startSeq
    end_seq = op.endSeq
    start = next((index for index, candidate in enumerate(nodes) if candidate.seq == start_seq), -1)
    end = next((index for index, candidate in enumerate(nodes) if candidate.seq == end_seq), -1)
    if start == -1 or end == -1 or start > end:
        raise ValueError(
            f"token surface: replace at seq {event.seq} has invalid current range {start_seq}-{end_seq}"
        )
    removed = sum(candidate.heuristic_tokens for candidate in nodes[start : end + 1])
    return _Plan(
        tokens=node.heuristic_tokens,
        delta_tokens=node.heuristic_tokens - removed,
        node=node,
        append=False,
        start=start,
        end=end,
    )


def _commit_surface_tokens(surface: list[_Node], plan: _Plan) -> None:
    """Apply one validated plan in place.

    :param surface: the exact surface the plan was built against.
    :param plan: the transition returned by :func:`_plan_surface_tokens`.
    """
    if plan.append:
        surface.append(plan.node)
        return
    surface[plan.start : plan.end + 1] = [plan.node]


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


def _event_type(event: Any) -> str:
    """Read one event's discriminator.

    :param event: committed session event.
    :returns: the ``type`` tag.
    """
    value = getattr(event, "type", None)
    return value if isinstance(value, str) else ""


def _data(event: Any, field: str) -> Any:
    """Read one field of an event payload.

    :param event: committed session event.
    :param field: payload field name.
    :returns: the field value, or ``None`` when the payload does not carry it.
    """
    data = getattr(event, "data", None)
    if isinstance(data, Mapping):
        return data.get(field)
    return getattr(data, field, None)


def _anchor_tokens(event: Any, header: dict[str, Any] | None) -> tuple[int, TokenUsage | None]:
    """Price the assistant settlement one ``assistant/message`` anchors.

    A settlement that reported provider usage anchors on the same route, so its
    content is priced exactly as the log assembled it; an empty assembled message
    prices as 0 rather than as bare role framing.

    :param event: the ``assistant/message`` event.
    :param header: the envelope in force at that event, or ``None``.
    :returns: the assistant message price and the usage eligible as a baseline.
    """
    usage = _data(event, "usage")
    if usage is not None and header is not None:
        message = _data(event, "message")
        content = getattr(message, "content", None) or []
        tokens = 0 if not content else estimate_content(content) + ROLE_OVERHEAD
        return tokens, usage if isinstance(usage, TokenUsage) else TokenUsage.model_validate(usage)
    message = derive_event_message(event)
    return (0 if message is None else estimate_message(message)), None


def _replay(session: Any) -> _Replay:
    """Rebuild the priced surface and the latest anchor from the log.

    :param session: session to replay through its current durable tail.
    :returns: the surface, the envelope in force, and the latest anchor.
    """
    surface: list[_Node] = []
    header: dict[str, Any] | None = None
    anchor: _Anchor | None = None
    for event in session.events:
        event_type = _event_type(event)
        if event_type == "request/header":
            header = canonical_header(_data(event, "header"))
        if not is_surface_event(event):
            continue
        plan = _plan_surface_tokens(surface, event)
        if event_type == "assistant/message":
            tokens, usage = _anchor_tokens(event, header)
            anchor = _Anchor(header=header, nodes=tuple(surface), assistant_tokens=tokens, usage=usage)
        _commit_surface_tokens(surface, plan)
    return _Replay(surface=tuple(surface), header=header, anchor=anchor)


# ---------------------------------------------------------------------------
# Meter
# ---------------------------------------------------------------------------


class TokenMeter:
    """Replay owner for one fixed estimator and per-session measurement."""

    def measure(self, session: Any, request_header: Any | None = None) -> TokenMeasurement:
        """Measure current request pressure and surface through the durable tail.

        Provider usage is reused only when the latest settled call's envelope
        matches ``request_header`` and its total is no lower than that call's
        full heuristic anchor; otherwise the whole surface is repriced.

        :param session: session to replay through its current durable tail.
        :param request_header: effective envelope replacing the latest logged
            one; omitted means "use the logged envelope".
        :returns: a detached measurement at the current log revision.
        :raises ValueError: when the replayed surface disagrees with the
            session's own surface, or a logged replacement names an unknown range.
        """
        replay = _replay(session)
        header = canonical_header(request_header) if request_header is not None else replay.header
        nodes, surface_tokens = price_surface(replay.surface)

        anchor = replay.anchor
        baseline_kind: TokenMeasurementBaseline
        if anchor is not None and header_equals(anchor.header, header):
            anchor_surface = price_surface(anchor.nodes)[1]
            anchor_total = anchor_surface + anchor.assistant_tokens
            estimated_anchor = estimate_tools_tokens(header) + anchor_total
            if anchor.usage is not None and usage_tokens(anchor.usage) >= estimated_anchor:
                baseline_kind = "usage"
                baseline_tokens = usage_tokens(anchor.usage)
                baseline_usage: TokenUsage | None = anchor.usage
            else:
                baseline_kind = "estimated"
                baseline_tokens = estimated_anchor
                baseline_usage = None
            delta_tokens = surface_tokens - anchor_total
        elif header is None and surface_tokens == 0:
            baseline_kind = "none"
            baseline_tokens = 0
            baseline_usage = None
            delta_tokens = 0
        else:
            baseline_kind = "estimated"
            baseline_tokens = estimate_tools_tokens(header) + surface_tokens
            baseline_usage = None
            delta_tokens = 0

        logged = list(session.surface_nodes())
        if len(logged) != len(nodes) or any(node.seq != seq for node, seq in zip(nodes, logged)):
            raise ValueError("token meter: surface mismatch")

        return TokenMeasurement(
            log_revision=session.last_seq + 1,
            baseline_kind=baseline_kind,
            baseline_tokens=baseline_tokens,
            baseline_usage=baseline_usage,
            surface_delta_tokens=delta_tokens,
            total_tokens=max(0, baseline_tokens + delta_tokens),
            surface_tokens=surface_tokens,
            nodes=tuple(nodes),
        )

    def estimate_message(self, message: Any) -> int:
        """Price one model-visible message with the fixed estimator.

        :param message: message to price without mutation.
        :returns: content and role-framing tokens.
        """
        return estimate_message(message)

    def context_pressure(self, session: Any) -> ContextPressure:
        """Read the latest provider-reported prompt size and route capacity.

        ``pressure_tokens`` is the prompt side of the newest usage sample (input
        plus cache traffic, never output), so it holds still while a turn
        streams. ``context_window`` comes from the newest envelope's
        ``context.contextWindow``, or from a newer ``request/context`` record.

        :param session: session whose committed usage and request capacity are read.
        :returns: context pressure; a field stays ``None`` until its source event
            is recorded.
        """
        pressure: int | None = None
        window: int | None = None
        for event in session.events:
            event_type = _event_type(event)
            if event_type == "assistant/message":
                usage = _data(event, "usage")
                if usage is not None:
                    data = usage if isinstance(usage, Mapping) else usage.model_dump()
                    prompt_side = sum(
                        data.get(name) or 0
                        for name in ("inputTokens", "cacheReadTokens", "cacheWriteTokens")
                        if isinstance(data.get(name), int)
                    )
                    pressure = prompt_side
            elif event_type == "request/header":
                header = _as_mapping(_data(event, "header"))
                context = header.get("context")
                if isinstance(context, Mapping) and isinstance(context.get("contextWindow"), int):
                    window = context["contextWindow"]
            elif event_type == "request/context":
                candidate = _data(event, "contextWindow")
                if isinstance(candidate, int):
                    window = candidate
        return ContextPressure(pressure_tokens=pressure, context_window=window)
