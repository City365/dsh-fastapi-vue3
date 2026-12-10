"""Per-turn and per-session provider-reported token usage.

Port of ``packages/llm/token-meter/src/{turn-usage,usage-projection}.ts`` at the
granularity ``docs/05-COMPACTION-AND-USAGE.md`` §1.4 fixes: attribution and the
compaction accounting, without the TypeScript attempt-lifecycle prover.

Buckets stay disjoint: ``input_tokens`` is the uncached prompt side only, so the
cache buckets are added once and an ``input`` that already included them would
double-count. ``reasoning_tokens`` is an output subset and is never added.

Deviation: the TypeScript fold proves a complete attempt lifecycle
(``step/start`` → ``assistant/attempt``/``assistant/message`` → ``llm/retry`` →
``step/end``) and reports nothing when any boundary is missing. This port
attributes each settlement that reported usage to its turn directly, which is
what §1.4 fixes; a retry that settled as an ``assistant/message`` is therefore
counted by its settlement alone.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ..pricing import cost_of, price_for
from .estimate import estimate_content

__all__ = ["SessionUsage", "TurnUsage", "session_usage", "turn_usage"]


@dataclass(frozen=True, slots=True)
class TurnUsage:
    """One turn's provider-reported usage and its projected cost."""

    turn: int
    requests: int
    """Number of assistant settlements in this turn that reported usage."""

    input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int
    total_tokens: int
    cost_usd: float | None
    """Cost of this turn, or ``None`` when its route is unpriced."""


@dataclass(frozen=True, slots=True)
class SessionUsage:
    """Whole-session usage, its per-turn breakdown, and compaction savings."""

    turns: tuple[TurnUsage, ...]
    input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int
    total_tokens: int
    cost_usd: float | None
    """Session cost; ``None`` when any turn is unpriced, so it never understates."""

    compaction_count: int
    compaction_shadowed_tokens: int
    compaction_summary_tokens: int
    compaction_saved_tokens: int
    """``max(0, shadowed - summary)``: what the compaction actually freed."""


@dataclass(slots=True)
class _TurnBucket:
    """Mutable accumulator for one turn."""

    turn: int
    requests: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    provider: str | None = None
    model: str | None = None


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


def _usage_buckets(usage: Any) -> dict[str, int]:
    """Read the disjoint buckets of one usage record.

    :param usage: usage model, mapping, or ``None``.
    :returns: bucket values; absent optional buckets read as 0.
    """
    if usage is None:
        return {"input": 0, "cache_read": 0, "cache_write": 0, "output": 0}
    data = usage if isinstance(usage, Mapping) else usage.model_dump()

    def bucket(name: str) -> int:
        value = data.get(name)
        return value if isinstance(value, int) else 0

    return {
        "input": bucket("inputTokens"),
        "cache_read": bucket("cacheReadTokens"),
        "cache_write": bucket("cacheWriteTokens"),
        "output": bucket("outputTokens"),
    }


def _route_of(event: Any) -> tuple[str | None, str | None]:
    """Read the provider and model that produced one assistant settlement.

    :param event: the ``assistant/message`` event.
    :returns: ``(provider, model)``; either is ``None`` when unattributed.
    """
    message = _data(event, "message")
    source = getattr(message, "source", None)
    if source is None and isinstance(message, Mapping):
        source = message.get("source")
    provider = getattr(source, "provider", None) if source is not None else None
    model = getattr(source, "model", None) if source is not None else None
    if isinstance(source, Mapping):
        provider = source.get("provider", provider)
        model = source.get("model", model)
    return (
        provider if isinstance(provider, str) and provider else None,
        model if isinstance(model, str) and model else None,
    )


def _turns(session: Any) -> list[TurnUsage]:
    """Fold every settlement into its owning turn.

    A settlement belongs to the newest ``turn/start``; a log that begins after
    ``turn/start`` (a resumed or filtered prefix) attributes to turn 0.

    :param session: session to read.
    :returns: turns in first-seen order.
    """
    buckets: dict[int, _TurnBucket] = {}
    current = 0
    for event in session.events:
        event_type = _event_type(event)
        if event_type == "turn/start":
            turn = _data(event, "turn")
            if isinstance(turn, int):
                current = turn
            continue
        if event_type != "assistant/message":
            continue
        usage = _data(event, "usage")
        if usage is None:
            continue
        turn_value = _data(event, "turn")
        key = turn_value if isinstance(turn_value, int) else current
        bucket = buckets.setdefault(key, _TurnBucket(turn=key))
        values = _usage_buckets(usage)
        bucket.requests += 1
        bucket.input_tokens += values["input"]
        bucket.cache_read_tokens += values["cache_read"]
        bucket.cache_write_tokens += values["cache_write"]
        bucket.output_tokens += values["output"]
        provider, model = _route_of(event)
        if provider is not None and model is not None:
            bucket.provider, bucket.model = provider, model

    turns: list[TurnUsage] = []
    for bucket in buckets.values():
        total = bucket.input_tokens + bucket.cache_read_tokens + bucket.cache_write_tokens + bucket.output_tokens
        price = price_for(bucket.provider, bucket.model) if bucket.provider and bucket.model else None
        cost = (
            cost_of(
                price,
                input_tokens=bucket.input_tokens,
                cache_read_tokens=bucket.cache_read_tokens,
                cache_write_tokens=bucket.cache_write_tokens,
                output_tokens=bucket.output_tokens,
            )
            if price is not None
            else None
        )
        turns.append(
            TurnUsage(
                turn=bucket.turn,
                requests=bucket.requests,
                input_tokens=bucket.input_tokens,
                cache_read_tokens=bucket.cache_read_tokens,
                cache_write_tokens=bucket.cache_write_tokens,
                output_tokens=bucket.output_tokens,
                total_tokens=total,
                cost_usd=cost,
            )
        )
    return turns


def _summary_tokens(event: Any) -> int:
    """Price the summary blocks one compaction recorded.

    :param event: the ``compaction/summary`` event.
    :returns: heuristic tokens of its frameless summary blocks.
    """
    summary = _data(event, "summary")
    if not summary:
        return 0
    return estimate_content(list(summary))


def _int_field(event: Any, field: str) -> int:
    """Read one non-negative integer payload field.

    :param event: committed session event.
    :param field: payload field name.
    :returns: the value, or 0 when it is absent or not an integer.
    """
    value = _data(event, field)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def turn_usage(session: Any) -> list[TurnUsage]:
    """Report per-turn usage for one session.

    :param session: session to read.
    :returns: one entry per turn that reported usage, in first-seen order.
    """
    return _turns(session)


def session_usage(session: Any) -> SessionUsage:
    """Report whole-session usage, its turns, and compaction savings.

    ``assistant/attempt`` events are not billed here: an attempt that produced no
    settlement is a retry the provider already accounted for in the settlement
    that replaced it.

    :param session: session to read.
    :returns: the session totals plus the per-turn breakdown.
    """
    turns = _turns(session)
    compaction_count = 0
    shadowed = 0
    summary_tokens = 0
    for event in session.events:
        event_type = _event_type(event)
        if event_type == "compaction/summary":
            compaction_count += 1
            shadowed += _int_field(event, "shadowedTokenCount")
            summary_tokens += _summary_tokens(event)
        elif event_type == "compaction/prune":
            shadowed += _int_field(event, "shadowedTokenCount")

    input_tokens = sum(turn.input_tokens for turn in turns)
    cache_read = sum(turn.cache_read_tokens for turn in turns)
    cache_write = sum(turn.cache_write_tokens for turn in turns)
    output = sum(turn.output_tokens for turn in turns)
    priced = [turn.cost_usd for turn in turns]
    cost: float | None = (
        sum(entry for entry in priced if entry is not None)
        if priced and all(entry is not None for entry in priced)
        else None
    )
    return SessionUsage(
        turns=tuple(turns),
        input_tokens=input_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        output_tokens=output,
        total_tokens=input_tokens + cache_read + cache_write + output,
        cost_usd=cost,
        compaction_count=compaction_count,
        compaction_shadowed_tokens=shadowed,
        compaction_summary_tokens=summary_tokens,
        compaction_saved_tokens=max(0, shadowed - summary_tokens),
    )
