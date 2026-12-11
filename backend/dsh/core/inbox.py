"""Queued user input for one agent: two pending lists and step claims.

Port of the driver-owned inbox in ``packages/core/agent-loop/src/inbox.ts``.
Two queues hold input by when the loop may consume it:

* ``next-turn`` — prompts that each own one turn;
* ``next-step`` — input merged into the next step of the running turn.

A claim removes the whole ``next-step`` queue plus one ``next-turn`` message
and parks the batch in ``claim`` until the step opens (``step/start``) or the
turn ends. An unopened claim returns to the head of ``next-turn`` so a turn
that ends before its first step never loses admitted input.

Example:
    >>> inbox = Inbox()
    >>> inbox.append("next-turn", message)
    >>> [item.id for item in inbox.claim("next-turn", turn=0)]  # doctest: +SKIP
    ['...']

Deviation:
    * The TypeScript inbox materializes its queues as a durable session
      projection over ``agent/inbox/spliced`` events. That event type belongs to
      ``dsh-agent`` and is not part of the Python event vocabulary, so the port
      keeps the queues in memory: a crash loses queued-but-unclaimed input while
      the committed transcript stays intact.
    * Dispatch notifications (``agent/inbox/inserted`` / ``claimed`` /
      ``discarded``) are not emitted; the loop reports status and stream frames
      through :meth:`Agent.subscribe` instead.
"""

from __future__ import annotations

from typing import Any, Literal

from dsh.contracts.messages import UserMessage

__all__ = ["Inbox", "InboxTarget"]

InboxTarget = Literal["next-turn", "next-step"]
"""Which pending list an operation addresses."""

_TARGETS: tuple[InboxTarget, ...] = ("next-turn", "next-step")


class Inbox:
    """Two ordered pending lists plus the current unopened step claim.

    :param on_discarded: optional callback invoked with messages a ``clear()``
        removes from the queues, before the claim is settled.
    """

    def __init__(self, *, on_discarded: Any = None, on_next_turn_changed: Any = None) -> None:
        self._queues: dict[InboxTarget, list[UserMessage]] = {"next-turn": [], "next-step": []}
        self._claim_pending: list[UserMessage] = []
        self._claim_interrupted: list[UserMessage] = []
        self._claim_discarded = False
        self._on_discarded = on_discarded
        self._on_next_turn_changed = on_next_turn_changed
        self._insert_listeners: list[Any] = []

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

    def _changed(self, target: InboxTarget) -> None:
        if target == "next-turn" and self._on_next_turn_changed is not None:
            self._on_next_turn_changed(self.next_turn)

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

    def enqueue(self, message: UserMessage, target: InboxTarget = "next-turn") -> None:
        """Append one message to a pending list.

        :param message: message to queue.
        :param target: pending list to extend.
        """
        self._queues[target].append(message)
        self._changed(target)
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
        self._queues[target].insert(0, message)
        self._changed(target)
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
        self._queues[target][index] = new_message
        self._changed(target)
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
        del self._queues[target][index]
        self._changed(target)
        return True

    def clear(self) -> None:
        """Durably discard all pending input, ``next-step`` before ``next-turn``.

        The current claim is marked discarded, so :meth:`return_claims` will not
        resurrect the batch a later ``turn/end`` would have returned.
        """
        self._claim_discarded = True
        for target in ("next-step", "next-turn"):
            removed = self._queues[target]
            self._queues[target] = []
            if removed:
                self._changed(target)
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
        claimed = list(self._queues["next-step"])
        self._queues["next-step"] = []
        if target == "next-turn" and self._queues["next-turn"]:
            claimed.append(self._queues["next-turn"].pop(0))
            self._changed(target)
        self._claim_pending = claimed
        return list(claimed)

    def return_claims(self) -> None:
        """Return the unopened-step claim to the head of ``next-turn``.

        Call before ``turn/end`` settles the claim; a cleared inbox does not
        resurrect its batch.
        """
        if not self._claim_discarded:
            self._return_claim(self._claim_pending)

    def restore_interrupted(self) -> None:
        """Return the claim an interrupted turn left for an unopened step."""
        self._return_claim(self._claim_interrupted)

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

    def _return_claim(self, claims: list[UserMessage]) -> None:
        """Prepend one claim list in order, skipping anything already queued.

        :param claims: claim messages to return.
        """
        if not claims:
            return
        queued = {message.id for message in self._queues["next-turn"] + self._queues["next-step"]}
        returning = [message for message in claims if message.id not in queued]
        self._queues["next-turn"][0:0] = returning
        if returning:
            self._changed("next-turn")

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
