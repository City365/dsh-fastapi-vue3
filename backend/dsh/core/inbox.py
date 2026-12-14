"""Queued user input for one agent: two pending lists and step claims.

Port of the driver-owned inbox in ``packages/core/agent-loop/src/inbox.ts``.
Two queues hold input by when the loop may consume it:

* ``next-turn`` — prompts that each own one turn;
* ``next-step`` — input merged into the next step of the running turn.

A claim removes the whole ``next-step`` queue plus one ``next-turn`` message
and parks the batch in ``claim`` until the user messages commit. Recovery
returns interrupted, uncommitted messages to the head of ``next-turn``.

Example:
    >>> inbox = Inbox()
    >>> inbox.append("next-turn", message)
    >>> [item.id for item in inbox.claim("next-turn", turn=0)]  # doctest: +SKIP
    ['...']

Deviation:
    * Dispatch notifications (``agent/inbox/inserted`` / ``claimed`` /
      ``discarded``) are not emitted over Cordis; the loop reports status and
      stream frames through :meth:`Agent.subscribe` instead.
    * When constructed with a ``session``, every queue mutation appends a
      durable ``agent/inbox/spliced`` event and replays those events on
      reopen so queued input survives process restarts with original IDs.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, Any, Literal

from dsh.contracts.events import AgentInboxSplicedData
from dsh.contracts.messages import UserMessage

if TYPE_CHECKING:  # pragma: no cover - typing only
    from dsh.core.session import Session

__all__ = ["Inbox", "InboxTarget", "reconstruct_inbox_queues", "replay_inbox"]

InboxTarget = Literal["next-turn", "next-step"]
"""Which pending list an operation addresses."""

_TARGETS: tuple[InboxTarget, ...] = ("next-turn", "next-step")


def _coerce_user_message(raw: Any) -> UserMessage:
    if isinstance(raw, UserMessage):
        return raw
    if isinstance(raw, dict):
        return UserMessage.model_validate(raw)
    if hasattr(raw, "model_dump"):
        return UserMessage.model_validate(raw.model_dump(mode="python"))
    raise TypeError(f"expected UserMessage, got {type(raw).__name__}")


def replay_inbox(
    events: Iterable[Any],
) -> tuple[dict[InboxTarget, list[UserMessage]], list[UserMessage]]:
    """Restore pending queues and messages claimed by an interrupted or still-open turn."""
    queues: dict[InboxTarget, list[UserMessage]] = {"next-turn": [], "next-step": []}
    claims: dict[str, UserMessage] = {}
    turn_open = False
    for event in events:
        event_type = getattr(event, "type", None)
        data = getattr(event, "data", None)
        if event_type == "turn/start":
            turn_open = True
            claims.clear()
        elif event_type == "turn/end":
            turn_open = False
            if data.reason.kind != "interrupted":
                claims.clear()
        elif event_type == "session/end-seed" and data.inherited:
            claims.clear()
        elif event_type == "user/message":
            claims.pop(data.id, None)
        if event_type != "agent/inbox/spliced" or data is None:
            continue
        target = getattr(data, "target", None) if not isinstance(data, dict) else data.get("target")
        if target not in _TARGETS:
            continue
        raw_start = getattr(data, "start", 0) if not isinstance(data, dict) else data.get("start", 0)
        raw_removed = (
            getattr(data, "removedCount", 0) if not isinstance(data, dict) else data.get("removedCount", 0)
        )
        raw_inserted = (
            getattr(data, "inserted", ()) if not isinstance(data, dict) else data.get("inserted", ())
        )
        queue = queues[target]
        start = int(raw_start)
        removed = int(raw_removed or 0)
        if not 0 <= start <= len(queue) or not 0 <= removed <= len(queue) - start:
            raise ValueError(f"invalid persisted inbox splice at session seq {event.seq}")
        inserted = [_coerce_user_message(item) for item in (raw_inserted or ())]
        # Older logs also recorded claims as removal-only splices inside an open turn.
        outcome = data.get("outcome") if isinstance(data, dict) else data.outcome
        if turn_open and outcome is None and not inserted:
            for message in queue[start : start + removed]:
                claims[message.id] = message
        discarded = data.get("discardedClaimIds") if isinstance(data, dict) else data.discardedClaimIds
        for message_id in discarded or ():
            claims.pop(message_id, None)
        for message in inserted:
            claims.pop(message.id, None)
        queue[start : start + removed] = inserted
        ids = [message.id for pending in queues.values() for message in pending]
        if len(ids) != len(set(ids)):
            raise ValueError(f"duplicate pending message at session seq {event.seq}")
    return queues, list(claims.values())


def reconstruct_inbox_queues(events: Iterable[Any]) -> dict[InboxTarget, list[UserMessage]]:
    """Restore the two pending queues without returning interrupted claims."""
    queues, _ = replay_inbox(events)
    return queues


class Inbox:
    """Two ordered pending lists plus the current unopened step claim.

    When bound to a :class:`~dsh.core.session.Session`, every queue mutation is
    durably recorded via ``agent/inbox/spliced`` events and replayed on startup
    so accepted queued input survives process restarts with its original IDs.

    :param session: optional owning session for durable log-backed queues.
    :param on_discarded: optional callback invoked with messages a ``clear()``
        removes from the queues, before the claim is settled.
    """

    def __init__(
        self,
        session: "Session | None" = None,
        *,
        on_discarded: Any = None,
        on_next_turn_changed: Any = None,
    ) -> None:
        self._on_next_turn_changed = on_next_turn_changed
        self._session = session
        if session is not None and hasattr(session, "events"):
            self._queues, restore = replay_inbox(session.events)
        else:
            self._queues = {"next-turn": [], "next-step": []}
        self._claim_pending: list[UserMessage] = []
        self._claim_interrupted: list[UserMessage] = []
        self._claim_discarded = False
        self._on_discarded = on_discarded
        self._insert_listeners: list[Any] = []
        self._parked: set[str] = set()
        if session is not None and hasattr(session, "events"):
            self.restore_claims(restore)
            # Automatic prompts cannot carry continuation permission across a restart.
            for message in self.next_turn + self.next_step:
                if message.source.kind == "goal":
                    self.remove(message.id)
            self._parked.update(
                message.id for messages in self._queues.values() for message in messages
                if message.source.kind != "schedule"
            )

    def subscribe_inserted(self, listener: Any) -> Any:
        """Subscribe to inbox insertions (``(target, message)``); returns a disposer."""
        self._insert_listeners.append(listener)

        def _dispose() -> None:
            try:
                self._insert_listeners.remove(listener)
            except ValueError:
                return

        return _dispose

    def _notify_inserted(self, target: InboxTarget, message: UserMessage) -> None:
        for listener in tuple(self._insert_listeners):
            try:
                listener(target, message)
            except Exception:  # noqa: BLE001 - subscriber failure never drops inbox input
                pass

    # -- queries ----------------------------------------------------------

    @property
    def next_turn(self) -> list[UserMessage]:
        """Prompts awaiting individual turns.

        :returns: the queue contents in order.
        """
        return list(self._queues["next-turn"])

    @property
    def next_step(self) -> list[UserMessage]:
        """Input awaiting the next step boundary.

        :returns: the queue contents in order.
        """
        return list(self._queues["next-step"])

    @property
    def has_pending(self) -> bool:
        """Whether either queue holds work the loop still owes.

        :returns: ``True`` when a pending message remains.
        """
        return bool(self._queues["next-turn"] or self._queues["next-step"])

    def wake_parked(self) -> None:
        """Release restored input after an explicit user send."""
        self._parked.clear()

    def can_claim(self, target: InboxTarget) -> bool:
        return any(message.id not in self._parked for message in self._queues[target])

    @property
    def has_runnable(self) -> bool:
        return any(self.can_claim(target) for target in _TARGETS)

    @property
    def claimed(self) -> list[UserMessage]:
        """Input taken by :meth:`claim` and not yet consumed by a step.

        :returns: the current claim in order.
        """
        return list(self._claim_pending)

    @property
    def interrupted(self) -> list[UserMessage]:
        """Input a previously interrupted turn left for an unopened step.

        :returns: the interrupted claim in order.
        """
        return list(self._claim_interrupted)

    # -- mutation ---------------------------------------------------------

    def _splice(
        self,
        target: InboxTarget,
        start: int,
        delete_count: int,
        inserted: Sequence[UserMessage],
        *,
        outcome: Literal["canceled"] | None = None,
        discarded_claim_ids: list[str] | None = None,
    ) -> list[UserMessage]:
        """Apply one normalized splice in memory and durably append it when session-backed."""
        queue = self._queues[target]
        actual_start = max(0, min(int(start), len(queue)))
        actual_delete = max(0, min(int(delete_count), len(queue) - actual_start))
        items = [_coerce_user_message(item) for item in inserted]
        if actual_delete == 0 and not items and not discarded_claim_ids:
            return []
        other_target: InboxTarget = "next-step" if target == "next-turn" else "next-turn"
        candidate = queue[:actual_start] + items + queue[actual_start + actual_delete :]
        seen_ids: set[str] = set()
        for msg in (*candidate, *self._queues[other_target]):
            if msg.id in seen_ids:
                raise ValueError(f'message "{msg.id}" is already pending')
            seen_ids.add(msg.id)
        removed = list(queue[actual_start : actual_start + actual_delete])
        if self._session is not None and callable(getattr(self._session, "append", None)):
            self._session.append(
                "agent/inbox/spliced",
                AgentInboxSplicedData(
                    target=target,
                    start=actual_start,
                    removedCount=actual_delete if actual_delete > 0 else None,
                    inserted=items,
                    outcome=outcome,
                    discardedClaimIds=discarded_claim_ids,
                ),
            )
        queue[actual_start : actual_start + actual_delete] = items
        if target == "next-turn" and self._on_next_turn_changed is not None:
            self._on_next_turn_changed(self.next_turn)
        return removed

    def enqueue(self, message: UserMessage, target: InboxTarget = "next-turn") -> None:
        """Append one message to a pending list.

        :param message: message to queue.
        :param target: pending list to extend.
        """
        self._splice(target, len(self._queues[target]), 0, [message])
        self._notify_inserted(target, message)

    def append(self, target: InboxTarget, message: UserMessage) -> None:
        """Append one message to a pending list.

        :param target: pending list to extend.
        :param message: message to append.
        """
        self.enqueue(message, target)

    def prepend(self, target: InboxTarget, message: UserMessage) -> None:
        """Prepend one message to a pending list.

        :param target: pending list to extend.
        :param message: message to prepend.
        """
        self._splice(target, 0, 0, [message])
        self._notify_inserted(target, message)

    def replace(self, message_id: str, new_message: UserMessage) -> bool:
        """Replace one pending message in place.

        :param message_id: identity of the pending message to replace.
        :param new_message: replacement message.
        :returns: whether the message was still pending.
        """
        location = self._locate(message_id)
        if location is None:
            return False
        target, index = location
        self._splice(target, index, 1, [new_message], outcome="canceled")
        return True

    def remove(self, message_id: str) -> bool:
        """Remove one pending message.

        :param message_id: identity of the pending message to remove.
        :returns: whether the message was still pending.
        """
        location = self._locate(message_id)
        if location is None:
            return False
        target, index = location
        self._splice(target, index, 1, [], outcome="canceled")
        return True

    def clear(self) -> None:
        """Durably discard all pending input, ``next-step`` before ``next-turn``.

        The current claim is marked discarded, so :meth:`return_claims` will not
        resurrect the batch a later ``turn/end`` would have returned.
        """
        discarded_claim_ids = [message.id for message in self._claim_pending]
        self._claim_discarded = True
        for target in ("next-step", "next-turn"):
            removed = self._splice(
                target, 0, len(self._queues[target]), [], outcome="canceled",
                discarded_claim_ids=(discarded_claim_ids or None) if target == "next-step" else None,
            )
            if removed and self._on_discarded is not None:
                for message in removed:
                    self._on_discarded(message)

    # -- claiming ---------------------------------------------------------

    def claim(self, target: InboxTarget, turn: int) -> list[UserMessage]:
        """Remove and return the batch proposed for one step.

        :param target: ``"next-turn"`` also consumes one queued turn.
        :param turn: turn that will own the claimed batch.
        :returns: next-step input followed by the queued turn, when requested.
        """
        self._claim_discarded = False
        if not self._parked:
            claimed = self._splice("next-step", 0, len(self._queues["next-step"]), [])
            if target == "next-turn" and self._queues["next-turn"]:
                claimed.extend(self._splice("next-turn", 0, 1, []))
        else:
            claimed = []
            for pending in _TARGETS[::-1]:
                if pending == "next-turn" and target != "next-turn":
                    continue
                index = 0
                while index < len(self._queues[pending]):
                    if self._queues[pending][index].id in self._parked:
                        index += 1
                        continue
                    claimed.extend(self._splice(pending, index, 1, []))
                    if pending == "next-turn":
                        break
        self._claim_pending = claimed
        return list(claimed)

    def commit_claims(self) -> None:
        """Release the claim once all its user messages are recorded."""
        self._claim_pending = []

    def return_claims(self) -> None:
        """Return the unopened-step claim to the head of ``next-turn``.

        Call before ``turn/end`` settles the claim; a cleared inbox does not
        resurrect its batch.
        """
        if not self._claim_discarded:
            self.restore_claims(self._claim_pending)

    def restore_interrupted(self) -> None:
        """Return the claim an interrupted turn left for an unopened step."""
        self.restore_claims(self._claim_interrupted)

    def settle_turn(self, reason_kind: str) -> None:
        """Settle the current claim when a turn ends.

        :param reason_kind: the ``turn/end`` reason kind; only ``"interrupted"``
            keeps the claim for the next turn.
        """
        if not self._claim_pending:
            return
        if reason_kind == "interrupted":
            self._claim_interrupted = self._claim_pending
        self._claim_pending = []

    def restore_claims(self, claims: list[UserMessage]) -> None:
        """Prepend one claim list in order, skipping anything already queued.

        :param claims: claim messages to return.
        """
        if not claims:
            return
        queued = {message.id for message in self._queues["next-turn"] + self._queues["next-step"]}
        returning = [message for message in claims if message.id not in queued]
        if returning:
            self._splice("next-turn", 0, 0, returning)

    def _locate(self, message_id: str) -> tuple[InboxTarget, int] | None:
        """Locate one pending identity across both queues.

        :param message_id: identity to find.
        :returns: the owning queue and index, or ``None`` when not pending.
        """
        for target in _TARGETS:
            for index, message in enumerate(self._queues[target]):
                if message.id == message_id:
                    return target, index
        return None
