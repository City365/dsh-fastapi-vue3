"""Tool-pairing balance over a session surface.

Port of ``packages/compaction/compaction/src/tool-pairing.ts``. Compaction
changes surface positions, so a safe cut is derived from tool-call/result
*content* in current surface order rather than from step markers:

* an ``assistant/message`` adds the number of ``tool-call`` blocks it declares;
* a ``tool/result`` subtracts one.

A surface of N sequences has N+1 cuts: entry ``i`` is the cut before sequence
``i``, and the final entry is the cut after the surface tail. A cut is balanced
when no unanswered call crosses it.

Example:
    >>> tool_pairing_balanced_before(session, first_call_seq)  # doctest: +SKIP
    True

Deviation:
    * No generation-keyed balance cache: every query folds the current surface.
      The TypeScript source caches cuts per ``surface.replaceGeneration``; the
      port recomputes in O(surface) instead, which keeps the projection free of
      session-lifetime state.
"""

from __future__ import annotations

from typing import Any

from dsh.core.session import Session

__all__ = [
    "tool_pairing_balanced_after",
    "tool_pairing_balanced_before",
]


def _event_delta(event: Any) -> int:
    """Return how one surface event changes the in-progress call count.

    :param event: surface event.
    :returns: declared tool calls for an assistant message, ``-1`` for a result.
    """
    event_type = getattr(event, "type", None)
    if event_type == "assistant/message":
        return sum(
            1 for block in event.data.message.content if getattr(block, "type", None) == "tool-call"
        )
    if event_type == "tool/result":
        return -1
    return 0


def _balance_cuts(session: Session) -> tuple[list[bool], dict[int, int]]:
    """Fold the current surface into cut balances and sequence positions.

    :param session: session whose surface is folded.
    :returns: the N+1 cut balances and each surface sequence's position.
    :raises ValueError: when a surface sequence has no log event, or a result
        arrives with no open call.
    """
    nodes = session.surface.nodes
    balances: list[bool] = [True]
    positions: dict[int, int] = {}
    in_progress = 0
    for index, seq in enumerate(nodes):
        event = session.event_at(seq)
        if event is None or getattr(event, "seq", None) != seq:
            raise ValueError(
                f"tool-pairing balance: surface seq {seq} has no matching session event (corrupt surface)"
            )
        in_progress += _event_delta(event)
        if in_progress < 0:
            raise ValueError(
                f"tool-pairing balance: tool/result at surface seq {seq} has no matching tool-call"
            )
        positions[seq] = index
        balances.append(in_progress == 0)
    return balances, positions


def _cut_balance(session: Session, seq: int, offset: int) -> bool:
    """Read the balance of one sequence's leading or trailing cut.

    :param session: session whose surface is read.
    :param seq: surface sequence whose cut is checked.
    :param offset: ``0`` for the cut before the sequence, ``1`` for after.
    :returns: whether no unanswered tool call crosses that cut.
    :raises ValueError: when the sequence is absent from the current surface.
    """
    balances, positions = _balance_cuts(session)
    index = positions.get(seq)
    if index is None:
        raise ValueError(f"tool-pairing balance: surface seq {seq} not found")
    return balances[index + offset]


def tool_pairing_balanced_before(session: Session, seq: int) -> bool:
    """Whether the cut immediately before a surface sequence is balanced.

    :param session: session whose surface is checked.
    :param seq: sequence whose leading cut is checked.
    :returns: ``True`` when no unanswered tool call crosses the cut.
    :raises ValueError: when the sequence is absent, the surface is corrupt, or a
        result has no preceding open call.
    """
    return _cut_balance(session, seq, 0)


def tool_pairing_balanced_after(session: Session, seq: int) -> bool:
    """Whether the cut immediately after a surface sequence is balanced.

    :param session: session whose surface is checked.
    :param seq: sequence whose trailing cut is checked.
    :returns: ``True`` when no unanswered tool call crosses the cut.
    :raises ValueError: when the sequence is absent, the surface is corrupt, or a
        result has no preceding open call.
    """
    return _cut_balance(session, seq, 1)
