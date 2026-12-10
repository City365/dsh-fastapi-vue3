"""Synthetic closers for a session log whose tail turn never finished.

Port of ``packages/core/session/src/repair.ts``. A crash can leave a persisted
log inside an open turn: an assistant message requested tool calls, some results
never landed, and no ``turn/end`` recorded the outcome. Providers reject a
dangling assistant call, so the log is closed before it is replayed:

1. every unanswered call receives an error ``tool/result`` (calls recorded as
   started say the outcome is unknown, calls never started say they never ran),
2. an open step receives ``step/end``,
3. the open turn receives ``turn/end{reason:{kind:"interrupted"}}``.

Example:
    >>> closers = open_turn_closers(session.events)
    >>> [closer.type for closer in closers]  # doctest: +SKIP
    ['tool/result', 'step/end', 'turn/end']

Deviation:
    * Synthetic events are appended through :meth:`Session.append`, so they take
      the current clock instead of reusing the last real event's timestamp; the
      sequences stay contiguous because the log is unchanged in between.
    * Only the ``interrupted`` and ``forked`` causes exist, and fork seeds are
      not modeled by this port, so ``forked`` closers are provided for callers
      that rebuild a branch cut and are otherwise unused.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from dsh.contracts.events import StepEndData, ToolResultData, TurnEndData
from dsh.contracts.messages import TextBlock, ToolResultMessage, ToolSource
from dsh.core.session import Session

__all__ = [
    "TOOL_NOT_STARTED",
    "TOOL_OUTCOME_UNKNOWN",
    "CloserEvent",
    "ToolCallRecovery",
    "interrupted_turn_closers",
    "open_turn_closers",
    "repair_open_turn",
]

TOOL_NOT_STARTED = "TOOL_NOT_STARTED"
"""Recovery code for a requested call that never reached a recorded start."""

TOOL_OUTCOME_UNKNOWN = "TOOL_OUTCOME_UNKNOWN"
"""Recovery code for a recorded call whose completed outcome was not recorded."""

OpenTurnCloseCause = Literal["interrupted", "forked"]

_CLOSER_TEXT: dict[str, dict[str, str]] = {
    "interrupted": {
        "started": (
            "The tool call was interrupted after it was recorded, but no result was durably "
            "recorded. Its outcome is unknown. Decide whether to retry from the tool semantics: "
            "retry only if the operation is read-only or idempotent; if it may have side effects, "
            "first verify external state or ask the user. Do not retry blindly."
        ),
        "not started": (
            "The tool call was interrupted before the Harness recorded it as started. "
            "Retry it if it is still needed."
        ),
    },
    "forked": {
        "started": (
            "The history inherited by this branch records this tool call starting but does not "
            "include its result. The parent session may have completed it after the fork point. "
            "Decide whether to retry from the tool semantics: retry only if the operation is "
            "read-only or idempotent; if it may have side effects, first verify external state or "
            "ask the user. Do not retry blindly."
        ),
        "not started": (
            "The history inherited by this branch has no record of this tool call starting. The "
            "parent session may have executed it after the fork point. Decide whether to retry "
            "from the tool semantics: retry only if the operation is read-only or idempotent; if "
            "it may have side effects, first verify external state or ask the user. Do not retry "
            "blindly."
        ),
    },
}


@dataclass(frozen=True)
class CloserEvent:
    """One synthetic event to append after an unbalanced log.

    :param type: event type tag.
    :param data: event payload.
    :param source_event_seqs: earlier sequences the event derives from.
    """

    type: str
    data: Any
    source_event_seqs: list[int] | None = None


class ToolCallRecovery:
    """Track unanswered assistant tool requests from committed events.

    :param cause: which close operation owns the synthetic wording.
    """

    def __init__(self, cause: OpenTurnCloseCause = "interrupted") -> None:
        self._cause: OpenTurnCloseCause = cause
        self._pending: dict[str, dict[str, Any]] = {}
        self._last: tuple[int, int] | None = None

    def observe(self, event: Any) -> None:
        """Consume the next committed event.

        :param event: the next event from the same session, in sequence order.
        """
        self._last = (event.seq, event.time)
        event_type = event.type
        if event_type in ("turn/start", "turn/end", "step/end"):
            self._pending.clear()
        elif event_type == "assistant/message":
            for block in event.data.message.content:
                if getattr(block, "type", None) == "tool-call":
                    self._pending[block.id] = {"turn": event.data.turn, "step": event.data.step, "callSeq": None}
        elif event_type == "tool/call":
            entry = self._pending.get(event.data.callId)
            if entry is not None:
                entry["callSeq"] = event.seq
        elif event_type == "tool/result":
            call_id = event.data.message.source.callId
            entry = self._pending.get(call_id)
            if (
                getattr(event, "surfaceOp", None) == "append"
                and entry is not None
                and entry["turn"] == event.data.turn
                and entry["step"] == event.data.step
            ):
                del self._pending[call_id]

    def results(self) -> list[CloserEvent]:
        """Build conservative error results in assistant order.

        :returns: pending ``tool/result`` payloads, empty when nothing is pending.
        """
        if self._last is None:
            return []
        text = _CLOSER_TEXT[self._cause]
        closers: list[CloserEvent] = []
        for call_id, entry in self._pending.items():
            started = entry["callSeq"] is not None
            message = ToolResultMessage(
                id=f"{self._cause}-tool-result-{call_id}-{entry['turn']}-{entry['step']}",
                content=[TextBlock(text=text["started"] if started else text["not started"])],
                source=ToolSource(callId=call_id),
                toolCallId=call_id,
                isError=True,
            )
            error = (
                {"name": "ToolOutcomeUnknownError", "code": TOOL_OUTCOME_UNKNOWN}
                if started
                else {"name": "ToolNotStartedError", "code": TOOL_NOT_STARTED}
            )
            closers.append(
                CloserEvent(
                    type="tool/result",
                    data=ToolResultData(turn=entry["turn"], step=entry["step"], message=message, error=error),
                    source_event_seqs=[entry["callSeq"]] if started else None,
                )
            )
        return closers


def open_turn_closers(
    events: Sequence[Any], cause: OpenTurnCloseCause = "interrupted"
) -> list[CloserEvent]:
    """Return synthetic events that close an open tail turn.

    :param events: the loaded durable log to scan; a valid prefix possibly with a
        crash tail.
    :param cause: which close operation owns the wording and the end reason.
    :returns: closers to append after ``events``, in order; empty when the log is
        already balanced.
    """
    open_turn: int | None = None
    open_step: int | None = None
    recovery = ToolCallRecovery(cause)
    for event in events:
        recovery.observe(event)
        event_type = event.type
        if event_type == "turn/start":
            open_turn = event.data.turn
            open_step = None
        elif event_type == "turn/end":
            open_turn = None
            open_step = None
        elif event_type == "step/start":
            open_step = event.data.step
        elif event_type == "step/end":
            open_step = None
    if open_turn is None or not events:
        return []
    closers = recovery.results()
    if open_step is not None:
        closers.append(CloserEvent("step/end", StepEndData(turn=open_turn, step=open_step)))
    closers.append(CloserEvent("turn/end", TurnEndData(turn=open_turn, reason={"kind": cause})))
    return closers


def interrupted_turn_closers(events: Sequence[Any]) -> list[CloserEvent]:
    """Crash-recovery closers for a persisted log with an interrupted tail turn.

    :param events: the persisted log to scan.
    :returns: the synthetic closers, or ``[]`` when the log is balanced.
    """
    return open_turn_closers(events, "interrupted")


def repair_open_turn(session: Session) -> int:
    """Close an interrupted tail turn in place.

    :param session: session whose log may end inside an open turn.
    :returns: how many synthetic events were appended.
    """
    closers = interrupted_turn_closers(session.events)
    for closer in closers:
        session.append(closer.type, closer.data, source_event_seqs=closer.source_event_seqs)
    return len(closers)
