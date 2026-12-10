"""One-shot session-lineage and event-relationship tracing helpers.

1:1 port of DeepSeek Harness 0.2.2-rc.5 ``session-query/src/tracing.ts``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from dsh.core.session import SessionHeader
from dsh.core.surface import SurfaceError, fold_surface
from dsh.session_query.errors import SessionQueryError
from dsh.session_query.types import (
    SessionEventRecord,
    SessionEventSurface,
    SessionEventTrace,
    SessionLineageNode,
    SessionLineageTrace,
    SessionRecord,
)

__all__ = ["event_records", "trace_event", "trace_session"]


def _event_sources(event: Any) -> list[int]:
    raw = getattr(event, "sourceEventSeqs", None)
    if not raw:
        return []
    return [int(seq) for seq in raw]


def _analyze_event_log(
    session_id: str,
    events: Sequence[Any],
) -> tuple[list[SessionEventRecord], dict[int, int], dict[int, list[int]]]:
    try:
        folded = fold_surface(events)
    except (SurfaceError, ValueError, TypeError) as error:
        raise SessionQueryError(
            f"invalid session surface: {error}",
            "SESSION_QUERY_INVALID_SURFACE",
        ) from error

    current = set(folded.nodes)
    replaced_by: dict[int, int] = {}
    replaced_event_seqs: dict[int, list[int]] = {}
    for replacement in folded.replacements:
        removed = [int(seq) for seq in replacement.shadowed_seqs]
        replaced_event_seqs[int(replacement.seq)] = removed
        for seq in removed:
            replaced_by[seq] = int(replacement.seq)

    records: list[SessionEventRecord] = []
    for event in events:
        seq = int(getattr(event, "seq", 0))
        surface: SessionEventSurface = (
            "current" if seq in current else ("shadowed" if seq in replaced_by else "log-only")
        )
        records.append(
            SessionEventRecord(
                sessionId=session_id,
                seq=seq,
                type=str(getattr(event, "type", "")),
                time=int(getattr(event, "time", 0)),
                surface=surface,
            )
        )
    return records, replaced_by, replaced_event_seqs


def event_records(session_id: str, events: Sequence[Any]) -> list[SessionEventRecord]:
    """Classify a raw event log with one canonical surface fold."""
    records, _, _ = _analyze_event_log(session_id, events)
    return records


def trace_event(
    session_id: str,
    header: SessionHeader,
    events: Sequence[Any],
    seq: int,
) -> SessionEventTrace:
    """Trace direct positional replacements and cited source events for one target seq."""
    if seq < 0 or seq >= len(events) or int(getattr(events[seq], "seq", -1)) != seq:
        raise SessionQueryError(
            f'session "{session_id}" has no event at seq {seq}',
            "SESSION_QUERY_EVENT_NOT_FOUND",
        )
    target = events[seq]
    records, replaced_by, replaced_event_seqs = _analyze_event_log(session_id, events)

    replacement_chain: list[int] = []
    replacement = replaced_by.get(seq)
    while replacement is not None:
        replacement_chain.append(replacement)
        replacement = replaced_by.get(replacement)

    derived_event_seqs: list[int] = []
    for event in events:
        ev_seq = int(getattr(event, "seq", 0))
        if ev_seq <= seq:
            continue
        if seq in _event_sources(event):
            derived_event_seqs.append(ev_seq)

    return SessionEventTrace(
        session=header,
        target=records[seq],
        replacedBy=replaced_by.get(seq),
        replacementChain=replacement_chain,
        replacedEventSeqs=replaced_event_seqs.get(seq, []),
        sourceEventSeqs=_event_sources(target),
        derivedEventSeqs=derived_event_seqs,
    )


def trace_session(records: Sequence[SessionRecord], session_id: str) -> SessionLineageTrace:
    """Trace one target's known ancestry and recursively known descendants."""
    by_id = {record.header.id: record for record in records}
    target = by_id.get(session_id)
    if target is None:
        raise SessionQueryError(
            f'session "{session_id}" not found',
            "SESSION_QUERY_SESSION_NOT_FOUND",
        )

    ancestors: list[SessionRecord] = []
    seen = {session_id}
    unresolved_parent: str | None = None
    parent_id = target.header.parentSession
    while parent_id is not None:
        if parent_id in seen:
            raise SessionQueryError(
                f'session lineage contains a cycle at "{parent_id}"',
                "SESSION_QUERY_INVALID_LINEAGE",
            )
        seen.add(parent_id)
        parent = by_id.get(parent_id)
        if parent is None:
            unresolved_parent = parent_id
            break
        ancestors.append(parent)
        parent_id = parent.header.parentSession

    children_by_parent: dict[str, list[SessionRecord]] = {}
    for record in records:
        p = record.header.parentSession
        if p is None:
            continue
        children_by_parent.setdefault(p, []).append(record)
    for children in children_by_parent.values():
        children.sort(key=lambda r: (r.header.createdAt, r.header.id))

    def _build_descendants(parent: str, path: set[str]) -> list[SessionLineageNode]:
        nodes: list[SessionLineageNode] = []
        for child in children_by_parent.get(parent, ()):
            cid = child.header.id
            if cid in path:
                raise SessionQueryError(
                    f'session lineage contains a cycle at "{cid}"',
                    "SESSION_QUERY_INVALID_LINEAGE",
                )
            nodes.append(
                SessionLineageNode(
                    session=child,
                    descendants=_build_descendants(cid, path | {cid}),
                )
            )
        return nodes

    descendants = _build_descendants(session_id, {session_id})
    if unresolved_parent is not None:
        return SessionLineageTrace(
            target=target,
            ancestors=ancestors,
            descendants=descendants,
            complete=False,
            root=None,
            unresolvedParentId=unresolved_parent,
        )
    return SessionLineageTrace(
        target=target,
        ancestors=ancestors,
        descendants=descendants,
        complete=True,
        root=ancestors[-1] if ancestors else target,
        unresolvedParentId=None,
    )
