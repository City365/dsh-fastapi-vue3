"""Surface retention selection and the log-recorded compaction transaction.

Port of ``packages/compaction/compaction-basic/src/region.ts``. Selection and
validation are read-only; the durable ``compaction/start`` marker is the
compaction lock, and every later failure makes exactly one ``compaction/end``
attempt so a failed close stays detectable as an unmatched start.

The successful transaction appends, in this order and without yielding between
the last three:

1. ``compaction/start``  — the lock;
2. ``compaction/summary`` — the summary, its range, and its shadow price;
3. ``user/message`` (``surfaceOp`` replace over ``[start, end]``, citing
   ``[start_seq, summary_seq, *shadowed_seqs]``) — the replacement itself;
4. ``compaction/end`` — the release.

Example:
    >>> result = await compact_surface_region(  # doctest: +SKIP
    ...     deps, session, start, end, agent, owner="current-turn", stability="whole-surface")

Deviation:
    * ``owner`` accepts ``None`` for a standalone manual bracket, an ``int`` to
      name the enclosing turn explicitly, or the string ``"current-turn"`` to
      derive it from the open turn, covering both the typed and the descriptive
      forms in the port specification.
    * Cancellation is an :class:`asyncio.Event`; a set event raises
      :class:`~dsh.contracts.errors.HarnessError` with code ``ABORTED`` so the
      transaction still records its single ``compaction/end`` before re-raising.
    * No ``session/event`` batching: :meth:`~dsh.core.session.Session.append` is
      already synchronous and notifies observers once per event.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from dsh.contracts.errors import HarnessError
from dsh.contracts.events import (
    CompactionEndData,
    CompactionStartData,
    CompactionSummaryData,
    EpochHeader,
)
from dsh.contracts.messages import create_user_message
from dsh.core.session import Session
from dsh.compaction.checkpoint import compact_checkpoint_source, frame_summary
from dsh.compaction.summarizer import SummarizationInput
from dsh.compaction.tool_pairing import tool_pairing_balanced_after, tool_pairing_balanced_before
from dsh.compaction.types import (
    CompactionResult,
    ManualCompactionError,
    RegionDependencies,
    SummaryResult,
    SurfaceChangedError,
    error_chain,
)

__all__ = [
    "CompactionEntryState",
    "assert_no_active_compaction",
    "compact_surface_region",
    "inspect_compaction_entry_state",
    "select_compactable_range",
    "validate_surface_region",
]

Stability = Literal["whole-surface", "selected-span"]
"""Surface relationship that must survive asynchronous summarization."""


@dataclass(frozen=True)
class CompactionEntryState:
    """Durable state inspected before a transaction opens.

    :param open_turn: the turn still open at the log tail, or ``None``.
    :param unmatched_compaction_start: latest opening marker with no close after it.
    :param latest_end_seed_seq: newest constructor-seed boundary, when any.
    """

    open_turn: int | None
    unmatched_compaction_start: Any
    latest_end_seed_seq: int | None


@dataclass(frozen=True)
class _Selection:
    """One validated inclusive span of current surface positions."""

    start: int
    end: int
    start_idx: int
    end_idx: int
    shadowed_seqs: tuple[int, ...]


@dataclass(frozen=True)
class _Prepared(_Selection):
    """A selection with its priced snapshot and replay input.

    :param measurement: the meter's result for the whole session.
    :param selected_nodes: priced nodes of the selected span.
    :param shadowed_token_count: fixed-heuristic price (the shadow price).
    :param shadowed_route_token_count: route-priced total, the shrink unit.
    :param input: the replayed conversation prefix to condense.
    """

    measurement: Any
    selected_nodes: tuple[Any, ...]
    shadowed_token_count: int
    shadowed_route_token_count: int
    input: SummarizationInput


@dataclass(frozen=True)
class _Summarized(_Prepared):
    """A prepared compaction plus its summary and framed checkpoint message."""

    summary_result: SummaryResult
    checkpoint_message: Any


def _checkpoint(signal: Any) -> None:
    """Raise when the caller cancelled the operation.

    :param signal: ``asyncio.Event`` or ``None``.
    :raises HarnessError: with code ``ABORTED`` when the event is set.
    """
    if signal is not None and getattr(signal, "is_set", lambda: False)():
        raise HarnessError("compaction aborted", "ABORTED")


def _system_head(session: Session, head_seq: int) -> Any:
    """Return the ``system/message`` holding surface node 0, when it is one.

    :param session: session supplying the log behind the surface.
    :param head_seq: seq at surface node 0 of a non-empty surface.
    :returns: the system head event, or ``None``.
    """
    head = session.event_at(head_seq)
    if head is None:
        return None
    return head if getattr(head, "type", None) == "system/message" else None


def select_compactable_range(
    session: Session, measurement: Any, retain_tokens: int
) -> tuple[int, int] | None:
    """Resolve the next range to compact.

    The range starts at the first non-system surface node, retains a priced
    recent tail, and never splits an assistant tool-call/result pair. A
    ``system/message`` at surface node 0 is never inside the range; without one
    the range starts at node 0.

    :param session: session supplying the authoritative current surface.
    :param measurement: unified pressure and surface measurement.
    :param retain_tokens: minimum recent-tail budget retained verbatim.
    :returns: the inclusive positional ``(start, end)`` seq range, or ``None``.
    :raises ValueError: when the measurement does not match the current surface.
    """
    priced = list(getattr(measurement, "nodes", ()) or ())
    if not priced:
        return None
    nodes = session.surface.nodes
    if len(nodes) != len(priced) or any(
        seq != getattr(node, "seq", None) for seq, node in zip(nodes, priced)
    ):
        raise ValueError("compaction: token-meter surface does not match the current session surface")

    first_idx = 0 if _system_head(session, nodes[0]) is None else 1

    accumulated = 0
    keep_from_idx = len(priced)
    for index in range(len(priced) - 1, -1, -1):
        accumulated += int(getattr(priced[index], "tokens", 0))
        keep_from_idx = index
        if accumulated >= retain_tokens:
            break
    if keep_from_idx <= first_idx:
        return None

    while keep_from_idx > first_idx:
        if tool_pairing_balanced_before(session, nodes[keep_from_idx]):
            break
        keep_from_idx -= 1
    if keep_from_idx <= first_idx:
        return None
    return (nodes[first_idx], nodes[keep_from_idx - 1])


def validate_surface_region(session: Session, start: int, end: int) -> _Selection:
    """Validate one requested surface-position span before asynchronous work.

    :param session: session whose surface is validated.
    :param start: inclusive first surface-node seq.
    :param end: inclusive last surface-node seq.
    :returns: the validated selection.
    :raises ValueError: when the range is missing, reversed, protected, or
        unbalanced at either edge.
    """
    nodes = session.surface.nodes
    try:
        start_idx = nodes.index(start)
    except ValueError:
        raise ValueError(f"compactRegion: start seq {start} not found in surface") from None
    try:
        end_idx = nodes.index(end)
    except ValueError:
        raise ValueError(f"compactRegion: end seq {end} not found in surface") from None
    if start_idx > end_idx:
        raise ValueError(
            f"compactRegion: start seq {start} (position {start_idx}) is after end seq {end} "
            f"(position {end_idx}) on the surface"
        )
    if start_idx == 0 and _system_head(session, nodes[0]) is not None:
        raise ValueError("compactRegion: the selected range includes the protected initial system message")
    if not tool_pairing_balanced_before(session, nodes[start_idx]):
        raise ValueError(
            f"compactRegion: start seq {start} is not a balanced boundary "
            "(would split a step's tool-call/result pair)"
        )
    if not tool_pairing_balanced_after(session, nodes[end_idx]):
        raise ValueError(
            f"compactRegion: end seq {end} is not a balanced boundary "
            "(would split a step, or the step is still open)"
        )
    return _Selection(
        start=start,
        end=end,
        start_idx=start_idx,
        end_idx=end_idx,
        shadowed_seqs=tuple(nodes[start_idx : end_idx + 1]),
    )


def inspect_compaction_entry_state(session: Session) -> CompactionEntryState:
    """Inspect open-turn, unmatched-compaction, and seed-boundary state.

    :param session: session whose log tail is scanned.
    :returns: the durable entry state of the session.
    """
    open_turn: int | None = None
    open_turn_known = False
    unmatched: Any = None
    compaction_entry_known = False
    latest_end_seed: int | None = None
    for event in reversed(session.events):
        event_type = getattr(event, "type", None)
        if latest_end_seed is None and event_type == "session/end-seed":
            latest_end_seed = event.seq
        if not compaction_entry_known:
            if event_type == "compaction/start":
                unmatched = event
                compaction_entry_known = True
            elif event_type == "compaction/end":
                compaction_entry_known = True
        if not open_turn_known:
            if event_type == "turn/start":
                open_turn = event.data.turn
                open_turn_known = True
            elif event_type == "turn/end":
                open_turn_known = True
        if open_turn_known and compaction_entry_known and latest_end_seed is not None:
            break
    return CompactionEntryState(
        open_turn=open_turn,
        unmatched_compaction_start=unmatched,
        latest_end_seed_seq=latest_end_seed,
    )


def _assert_compaction_inactive(
    unmatched_start: Any, latest_end_seed_seq: int | None, stage: str
) -> None:
    """Reject a durable unmatched compaction marker still holding the lock.

    :param unmatched_start: latest opening marker with no close after it.
    :param latest_end_seed_seq: newest constructor-seed boundary, when any.
    :param stage: operation label included in the busy diagnostic.
    :raises ManualCompactionError: with code ``busy`` while the lock is held.
    """
    if unmatched_start is None:
        return
    if latest_end_seed_seq is not None and latest_end_seed_seq > unmatched_start.seq:
        return
    raise ManualCompactionError(
        "busy",
        f"{stage}: compaction already in progress; the session compaction lock is already active",
    )


def assert_no_active_compaction(session: Session, stage: str) -> None:
    """Recheck the durable compaction lock after an asynchronous policy decision.

    :param session: session whose latest marker state is inspected.
    :param stage: operation label included in the busy diagnostic.
    :raises ManualCompactionError: with code ``busy`` while the lock is held.
    """
    entry = inspect_compaction_entry_state(session)
    _assert_compaction_inactive(entry.unmatched_compaction_start, entry.latest_end_seed_seq, stage)


def _prepare(dependencies: RegionDependencies, session: Session, selection: _Selection) -> _Prepared:
    """Snapshot pricing and replay input for a validated surface range.

    :param dependencies: meter and summarizer collaborators.
    :param session: session whose surface is priced.
    :param selection: validated span.
    :returns: the prepared compaction.
    :raises SurfaceChangedError: when the priced span no longer matches.
    """
    measurement = dependencies.meter.measure(session)
    nodes = list(getattr(measurement, "nodes", ()) or ())
    selected = tuple(nodes[selection.start_idx : selection.end_idx + 1])
    if len(selected) != len(selection.shadowed_seqs) or any(
        getattr(node, "seq", None) != seq for node, seq in zip(selected, selection.shadowed_seqs)
    ):
        raise SurfaceChangedError("compaction: selected surface changed before summarization began")
    return _Prepared(
        start=selection.start,
        end=selection.end,
        start_idx=selection.start_idx,
        end_idx=selection.end_idx,
        shadowed_seqs=selection.shadowed_seqs,
        measurement=measurement,
        selected_nodes=selected,
        shadowed_token_count=sum(int(getattr(node, "heuristic_tokens", 0)) for node in selected),
        shadowed_route_token_count=sum(int(getattr(node, "tokens", 0)) for node in selected),
        input=build_summarization_input(session, selection.shadowed_seqs),
    )


def build_summarization_input(session: Session, shadowed_seqs: Sequence[int]) -> SummarizationInput:
    """Reconstruct the cacheable prefix the summarizer condenses.

    :param session: session supplying the surface head, request header, and
        per-node projection.
    :param shadowed_seqs: the surface-node seqs being compacted, in order.
    :returns: the replayed conversation prefix and its tool declarations.
    """
    header = session.request_header()
    nodes = session.surface.nodes
    head = _system_head(session, nodes[0]) if nodes else None
    system = None if head is None else session.derive_event_message(head)
    region: list[Any] = []
    for seq in shadowed_seqs:
        event = session.event_at(seq)
        if event is None:
            continue
        message = session.derive_event_message(event)
        if message is not None:
            region.append(message)
    tools = None if header is None else getattr(header, "tools", None)
    return SummarizationInput(
        messages=region if system is None else [system, *region],
        tools=tools,
    )


async def _summarize(
    dependencies: RegionDependencies,
    prepared: _Prepared,
    session: Session,
    agent: Any,
    compaction_id: str,
    source_command_id: str | None,
    assert_stable: Any,
    signal: Any,
) -> _Summarized:
    """Run the summarizer, retrying once through the recovery hook, and frame it.

    :param dependencies: meter, summarizer, and recovery hook.
    :param prepared: the priced selection.
    :param session: session being compacted.
    :param agent: agent passed to the summarizer and recovery hook.
    :param compaction_id: transaction identity for the checkpoint source.
    :param source_command_id: initiating manual command, when present.
    :param assert_stable: stability check applied before any retry.
    :param signal: optional cancellation event.
    :returns: the prepared compaction with its summary and checkpoint message.
    :raises SurfaceChangedError: when the surface changed under the summary.
    :raises HarnessError: when the framed summary is not smaller than the span.
    """
    current = prepared
    while True:
        _checkpoint(signal)
        try:
            summary_result = await dependencies.summarize(current.input, agent, signal)
            break
        except Exception as error:  # noqa: BLE001 - the recovery hook classifies it
            if signal is not None and getattr(signal, "is_set", lambda: False)():
                raise
            assert_stable(dependencies, session, current)
            if not dependencies.recover(error, agent, current.shadowed_seqs, signal):
                raise
            current = _prepare(
                dependencies, session, validate_surface_region(session, current.start, current.end)
            )
    checkpoint_message = create_user_message(
        frame_summary(summary_result.summary),
        source=compact_checkpoint_source(compaction_id, source_command_id),
    )
    framed_tokens = int(dependencies.meter.estimate_message(checkpoint_message))
    if framed_tokens >= current.shadowed_route_token_count:
        raise HarnessError(
            "summary is not smaller than the shadowed content "
            f"({framed_tokens} estimated framed tokens >= {current.shadowed_route_token_count})",
            "COMPACTION_SUMMARY_NOT_SMALLER",
        )
    return _Summarized(
        start=current.start,
        end=current.end,
        start_idx=current.start_idx,
        end_idx=current.end_idx,
        shadowed_seqs=current.shadowed_seqs,
        measurement=current.measurement,
        selected_nodes=current.selected_nodes,
        shadowed_token_count=current.shadowed_token_count,
        shadowed_route_token_count=current.shadowed_route_token_count,
        input=current.input,
        summary_result=summary_result,
        checkpoint_message=checkpoint_message,
    )


def _assert_whole_surface_unchanged(
    dependencies: RegionDependencies, session: Session, prepared: _Prepared
) -> None:
    """Reject a summary prepared against any earlier surface generation.

    :param dependencies: meter and summarizer collaborators.
    :param session: session whose surface is re-measured.
    :param prepared: the prepared compaction.
    :raises SurfaceChangedError: when the surface nodes changed.
    """
    current = list(getattr(dependencies.meter.measure(session), "nodes", ()) or ())
    expected = list(getattr(prepared.measurement, "nodes", ()) or ())
    if _nodes_key(current) != _nodes_key(expected):
        raise SurfaceChangedError("compaction: session surface changed during summarization")


def _assert_selected_span_stable(
    dependencies: RegionDependencies, session: Session, prepared: _Prepared
) -> None:
    """Require only that the selected span stay a valid, equally priced target.

    :param dependencies: meter and summarizer collaborators.
    :param session: session whose surface is re-validated.
    :param prepared: the prepared compaction.
    :raises SurfaceChangedError: when the span is no longer valid or changed.
    """
    try:
        current = validate_surface_region(session, prepared.start, prepared.end)
    except ValueError as error:
        raise SurfaceChangedError(
            "compaction: the selected span is no longer a valid replacement target", cause=error
        ) from error
    if tuple(current.shadowed_seqs) != tuple(prepared.shadowed_seqs):
        raise SurfaceChangedError("compaction: the selected span changed during summarization")
    measured = tuple(
        list(getattr(dependencies.meter.measure(session), "nodes", ()) or ())[
            current.start_idx : current.end_idx + 1
        ]
    )
    if _nodes_key(measured) != _nodes_key(prepared.selected_nodes):
        raise SurfaceChangedError("compaction: the selected span was rewritten during summarization")


def _nodes_key(nodes: Sequence[Any]) -> tuple[tuple[Any, ...], ...]:
    """Project priced nodes into a comparable tuple.

    :param nodes: priced surface nodes.
    :returns: per-node ``(seq, tokens, heuristic_tokens)`` tuples.
    """
    return tuple(
        (getattr(node, "seq", None), getattr(node, "tokens", None), getattr(node, "heuristic_tokens", None))
        for node in nodes
    )


def _commit_body(
    session: Session, start_event: Any, summarized: _Summarized
) -> dict[str, Any]:
    """Append the summary record and the replacement body without yielding.

    :param session: session being compacted.
    :param start_event: the committed ``compaction/start`` event.
    :param summarized: the summarized compaction.
    :returns: the result fields that precede ``end_seq``.
    """
    summary_result = summarized.summary_result
    summary_blocks = [_block_payload(block) for block in summary_result.summary]
    raw_blocks = (
        None
        if summary_result.raw_output is None
        else [_block_payload(block) for block in summary_result.raw_output]
    )
    call_record: dict[str, Any] = {}
    if summary_result.llm_stream_call:
        if raw_blocks is not None:
            call_record["rawOutput"] = raw_blocks
        call_record["llmStreamCall"] = True
    elif raw_blocks is not None:
        call_record["rawOutput"] = raw_blocks

    data = CompactionSummaryData(
        compactionId=start_event.data.compactionId,
        summary=summary_blocks,
        shadowedRange={"start": summarized.start, "end": summarized.end},
        shadowedSeqs=list(summarized.shadowed_seqs),
        shadowedTokenCount=summarized.shadowed_token_count,
        provider=summary_result.provider,
        model=summary_result.model,
        maxTokens=summary_result.max_tokens,
        **call_record,
    )
    if start_event.data.sourceCommandId is not None:
        data.sourceCommandId = start_event.data.sourceCommandId
    if summary_result.usage is not None:
        data.usage = (
            summary_result.usage.model_dump(mode="json", by_alias=True, exclude_none=True)
            if hasattr(summary_result.usage, "model_dump")
            else dict(summary_result.usage)
        )
    summary_event = session.append("compaction/summary", data)
    session.append(
        "user/message",
        summarized.checkpoint_message,
        surface_op={"op": "replace", "startSeq": summarized.start, "endSeq": summarized.end},
        source_event_seqs=[start_event.seq, summary_event.seq, *summarized.shadowed_seqs],
    )
    return {
        "compaction_id": start_event.data.compactionId,
        "source_command_id": start_event.data.sourceCommandId,
        "start_seq": start_event.seq,
        "summary_seq": summary_event.seq,
        "summary": summary_blocks,
        "shadowed_range": {"start": summarized.start, "end": summarized.end},
        "shadowed_seqs": list(summarized.shadowed_seqs),
        "shadowed_token_count": summarized.shadowed_token_count,
    }


def _block_payload(block: Any) -> dict[str, Any]:
    """Project one content block into its lossless JSON mapping.

    :param block: content block model or an already-decoded mapping.
    :returns: the block as a plain mapping.
    """
    if hasattr(block, "model_dump"):
        return block.model_dump(mode="json", by_alias=True, exclude_none=True)
    return dict(block)


def _manual_failure(failure: BaseException, stage: str) -> ManualCompactionError:
    """Classify one closed manual attempt without weakening cancellation precedence.

    :param failure: the captured transaction failure.
    :param stage: ``"summary"`` or ``"commit"``.
    :returns: the classified manual failure.
    """
    if stage == "commit":
        return ManualCompactionError(
            "commit", "manual compaction did not commit cleanly", cause=failure
        )
    if isinstance(failure, SurfaceChangedError):
        return ManualCompactionError(
            "changed", "the compacted history changed during manual compaction", cause=failure
        )
    return ManualCompactionError(
        "summary", "manual compaction could not produce a smaller summary", cause=failure
    )


async def compact_surface_region(
    dependencies: RegionDependencies,
    session: Session,
    start: int,
    end: int,
    agent: Any,
    *,
    owner: int | Literal["current-turn"] | None,
    stability: Stability,
    flush: Any = None,
    source_command_id: str | None = None,
    signal: Any = None,
) -> CompactionResult:
    """Run the single compaction transaction over one selected positional span.

    :param dependencies: conversation meter and summarizer collaborators.
    :param session: session whose surface is mutated.
    :param start: inclusive first surface-node seq.
    :param end: inclusive last surface-node seq.
    :param agent: agent passed to the summarizer.
    :param owner: ``None`` for a standalone manual bracket, an explicit turn
        number, or ``"current-turn"`` to derive it from the open turn.
    :param stability: which surface relationship must survive summarization.
    :param flush: optional durability checkpoint awaited after a clean close.
    :param source_command_id: initiating manual command, when present.
    :param signal: optional cancellation event.
    :returns: the successful durable compaction result.
    :raises ManualCompactionError: for an expected manual failure, classified by
        cause; automatic callers re-raise the original failure instead.
    """
    if owner is None:
        _checkpoint(signal)
    selection = validate_surface_region(session, start, end)
    entry = inspect_compaction_entry_state(session)
    _assert_compaction_inactive(entry.unmatched_compaction_start, entry.latest_end_seed_seq, "compaction")

    if owner is None:
        if entry.open_turn is not None:
            raise ManualCompactionError(
                "busy", "manual compaction: the session already has an open turn"
            )
        resolved_owner: int | None = None
    elif owner == "current-turn":
        if entry.open_turn is None:
            raise ValueError(
                "compactRegion: no open turn — automatic compaction events must be enclosed in a turn"
            )
        resolved_owner = entry.open_turn
    else:
        resolved_owner = owner

    compaction_id = str(uuid.uuid4())
    lifecycle: dict[str, Any] = {"compactionId": compaction_id, "turn": resolved_owner}
    if source_command_id is not None:
        lifecycle["sourceCommandId"] = source_command_id
    start_event = session.append("compaction/start", CompactionStartData(**lifecycle))
    assert_stable = (
        _assert_whole_surface_unchanged if stability == "whole-surface" else _assert_selected_span_stable
    )

    failure: BaseException | None = None
    failure_stage = "summary"
    flush_failure: BaseException | None = None
    result: CompactionResult | None = None
    closed = False
    closing = False
    stage = "summary"

    try:
        prepared = _prepare(dependencies, session, selection)
        summarized = await _summarize(
            dependencies,
            prepared,
            session,
            agent,
            compaction_id,
            source_command_id,
            assert_stable,
            signal,
        )
        if owner is None:
            _checkpoint(signal)
        assert_stable(dependencies, session, summarized)
        stage = "commit"
        pending = _commit_body(session, start_event, summarized)
        closing = True
        end_event = session.append(
            "compaction/end",
            CompactionEndData(compactionId=compaction_id, sourceCommandId=source_command_id, turn=resolved_owner),
        )
        closed = True
        result = CompactionResult(end_seq=end_event.seq, **pending)
    except Exception as error:  # noqa: BLE001 - every failure closes the bracket once
        failure = error
        failure_stage = "commit" if closing else stage
        if not closing:
            closing = True
            try:
                closed_payload = {
                    "compactionId": compaction_id,
                    "turn": resolved_owner,
                    "error": error_chain(error),
                }
                if source_command_id is not None:
                    closed_payload["sourceCommandId"] = source_command_id
                session.append("compaction/end", CompactionEndData(**closed_payload))
                closed = True
            except Exception as close_error:  # noqa: BLE001 - the close failure becomes the reported one
                failure = close_error
                failure_stage = "commit"

    if closed and flush is not None:
        try:
            await flush()
        except Exception as error:  # noqa: BLE001 - a failed checkpoint is reported separately
            flush_failure = error

    if owner is None:
        _checkpoint(signal)
    if failure is not None:
        if owner is None:
            raise _manual_failure(failure, failure_stage) from failure
        raise failure
    if flush_failure is not None:
        raise ManualCompactionError(
            "persistence",
            "manual compaction durability checkpoint failed",
            cause=flush_failure,
        ) from flush_failure
    if result is None:
        raise HarnessError("compaction committed without a result", "COMPACTION_NO_RESULT")
    return result
