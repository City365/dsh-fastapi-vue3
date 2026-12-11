"""Session branching / forking over a committed event prefix.

1:1 port of ``packages/core/session/src/fork.ts`` and the fork workflow of
``packages/core/agent-loop``:

1. Resolves the fork boundary from ``up_to_turn``, ``up_to_seq``, or the full
   source log.
2. Marks the new session as seeded. Only side conversations link to their source.
3. Copies the inclusive event prefix preserving surface operations and
   ``sourceEventSeqs`` / ``ignorable`` markers.
4. Appends ``session/end-seed`` with ``EndSeedData(inherited=True)`` to mark
   the cut between inherited history and live events.
5. Closes any open step/turn (and any unanswered tool calls) using
   :func:`~dsh.core.repair.open_turn_closers` with ``cause="forked"``
   (:class:`~dsh.contracts.events.ForkedTurnEnd`).
"""

from __future__ import annotations

from typing import Any

from dsh.contracts.events import EndSeedData, SURFACE_EVENT_TYPES
from dsh.core.repair import open_turn_closers
from dsh.core.session import Session, SessionStore

__all__ = [
    "completed_turn_prefix",
    "fork_session",
    "latest_completed_prefix_boundary",
    "resolve_fork_boundary",
]


def _is_append_surface_op(event: Any) -> bool:
    op = getattr(event, "surfaceOp", None)
    if op == "append":
        return True
    if isinstance(op, dict) and op.get("op") == "append":
        return True
    return False


def latest_completed_prefix_boundary(events: list[Any]) -> int | None:
    """Resolve the omitted-boundary default matching 0.2.2-rc.5 ``api-session-controller/src/commands.ts:75``.

    Finds the last ``turn/end``, absorbs subsequent standalone events, and stops
    before the next ``turn/start``, appended ``user/message``, or ``agent/inbox/spliced``.
    Returns ``None`` when no turn has completed yet.
    """
    last_turn_end_idx: int | None = None
    for idx in range(len(events) - 1, -1, -1):
        if getattr(events[idx], "type", None) == "turn/end":
            last_turn_end_idx = idx
            break
    if last_turn_end_idx is None:
        return None
    boundary = last_turn_end_idx
    for idx in range(last_turn_end_idx + 1, len(events)):
        ev = events[idx]
        ev_type = getattr(ev, "type", None)
        if (
            ev_type == "turn/start"
            or (ev_type == "user/message" and _is_append_surface_op(ev))
            or ev_type == "agent/inbox/spliced"
        ):
            break
        boundary = idx
    return boundary


def completed_turn_prefix(events: list[Any]) -> list[Any]:
    """Return events ``0..last_turn_end`` inclusive (empty when no turn completed).

    1:1 port of 0.2.2-rc.5 ``subagent-fork-in-process/src/index.ts:46``.
    """
    for idx in range(len(events) - 1, -1, -1):
        if getattr(events[idx], "type", None) == "turn/end":
            return list(events[: idx + 1])
    return []


def resolve_fork_boundary(
    events: list[Any],
    *,
    up_to_turn: int | None = None,
    up_to_seq: int | None = None,
) -> int:
    """Resolve the inclusive source-event sequence index for a fork.

    :param events: source session events in contiguous sequence order.
    :param up_to_turn: inclusive turn index to keep through.
    :param up_to_seq: inclusive event sequence number to keep through.
    :returns: inclusive boundary index, or ``-1`` when ``events`` is empty and
        neither bound was specified.
    :raises ValueError: when both bounds are given, or the requested bound
        does not exist in ``events``.
    """
    if up_to_turn is not None and up_to_seq is not None:
        raise ValueError("fork_session: specify at most one of up_to_turn or up_to_seq")

    if up_to_seq is not None:
        if not isinstance(up_to_seq, int) or isinstance(up_to_seq, bool):
            raise ValueError(f"fork_session: up_to_seq must be an integer, got {up_to_seq!r}")
        if up_to_seq < 0 or up_to_seq >= len(events):
            raise ValueError(
                f"fork_session: up_to_seq {up_to_seq} is out of range for log of length {len(events)}"
            )
        return up_to_seq

    if up_to_turn is not None:
        if not isinstance(up_to_turn, int) or isinstance(up_to_turn, bool) or up_to_turn < 0:
            raise ValueError(f"fork_session: up_to_turn must be a non-negative integer, got {up_to_turn!r}")
        seen_turn = False
        boundary = -1
        for idx, event in enumerate(events):
            event_type = getattr(event, "type", None)
            if event_type == "turn/start":
                turn_no = getattr(event.data, "turn", None)
                if turn_no == up_to_turn:
                    seen_turn = True
                    boundary = idx
                elif seen_turn:
                    # A subsequent turn began before the target turn closed; stop just before it.
                    break
            elif seen_turn:
                boundary = idx
                if event_type == "turn/end" and getattr(event.data, "turn", None) == up_to_turn:
                    break
        if not seen_turn:
            raise ValueError(f"fork_session: turn {up_to_turn} not found in source session")
        return boundary

    boundary = latest_completed_prefix_boundary(events)
    if boundary is None:
        raise ValueError("fork_session: cannot fork session before any turn has completed")
    return boundary


def _source_model(source_session: Session) -> str:
    """Infer the active model id from the source session's latest ``request/context``."""
    event = source_session.last_event_of("request/context")
    if event is not None:
        model = getattr(getattr(event, "data", None), "model", None)
        if isinstance(model, str) and model:
            return model
    return "deepseek-chat"


def fork_session(
    store: SessionStore,
    source_session: Session,
    *,
    up_to_turn: int | None = None,
    up_to_seq: int | None = None,
    origin: str | None = None,
    title: str | None = None,
) -> Session:
    """Fork ``source_session`` into a new persisted session in ``store``.

    :param store: session store that creates and persists the forked session.
    :param source_session: parent session whose prefix is inherited.
    :param up_to_turn: optional inclusive turn number to fork after.
    :param up_to_seq: optional inclusive event sequence number to fork after.
    :param title: optional display title for the forked session; defaults to
        ``"<source title> (fork)"`` when the parent has a title.
    :returns: the newly created and persisted forked :class:`Session`.
    :raises ValueError: when ``up_to_turn`` / ``up_to_seq`` is invalid.
    """
    if origin not in (None, "side"):
        raise ValueError('fork origin must be "side" when specified')
    if origin == "side" and source_session.header.origin == "subagent":
        raise ValueError("a subagent session cannot be the source of a side conversation")
    source_events = source_session.events
    boundary = resolve_fork_boundary(source_events, up_to_turn=up_to_turn, up_to_seq=up_to_seq)
    prefix = source_events[: boundary + 1] if boundary >= 0 else []

    header_meta: dict[str, Any] = {"isSeeded": True}
    if origin == "side":
        header_meta.update(origin="side", parentSession=source_session.id)
    if source_session.header.agentPreset is not None:
        header_meta["agentPreset"] = source_session.header.agentPreset

    effective_title = title
    if effective_title is None and source_session.header.title:
        effective_title = f"{source_session.header.title} (fork)"

    forked = store.create(
        cwd=source_session.header.cwd,
        model=_source_model(source_session),
        title=effective_title,
        header_meta=header_meta,
    )

    for event in prefix:
        event_type = str(getattr(event, "type"))
        ignorable = bool(getattr(event, "ignorable", False))
        orig_time = getattr(event, "time", None)
        if event_type in SURFACE_EVENT_TYPES:
            surface_op = getattr(event, "surfaceOp", "append")
            source_seqs = getattr(event, "sourceEventSeqs", None)
            forked.append(
                event_type,
                event.data,
                surface_op=surface_op,
                source_event_seqs=source_seqs,
                ignorable=ignorable,
                time=orig_time,
            )
        else:
            forked.append(event_type, event.data, ignorable=ignorable, time=orig_time)

    # Mark the boundary between inherited prefix events and child-owned events,
    # keeping source boundary timestamp per 0.2.2-rc.5 session/src/fork.ts:26.
    end_seed_time = getattr(prefix[-1], "time", None) if prefix else None
    forked.append("session/end-seed", EndSeedData(inherited=True), time=end_seed_time)

    # Close any open tool call, step, or turn with ForkedTurnEnd semantics.
    closers = open_turn_closers(forked.events, cause="forked")
    for closer in closers:
        forked.append(
            closer.type,
            closer.data,
            source_event_seqs=closer.source_event_seqs,
            time=end_seed_time,
        )

    return forked
