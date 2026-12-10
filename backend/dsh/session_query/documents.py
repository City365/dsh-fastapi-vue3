"""Shared event metadata and semantic-document projection.

1:1 port of DeepSeek Harness 0.2.2-rc.5 ``session-query/src/documents.ts``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from dsh.core.surface import SurfaceError, fold_surface
from dsh.session_query.errors import SessionQueryError
from dsh.session_query.extraction import extract_session_event_text
from dsh.session_query.types import (
    SessionEventRecord,
    SessionEventSearchDocument,
    SessionEventSurface,
)

__all__ = [
    "build_session_event_records",
    "build_session_event_search_documents",
    "classify_surface",
]


def classify_surface(events: Sequence[Any]) -> dict[int, SessionEventSurface]:
    """Fold one contiguous raw event log and label surface nodes as ``current`` or ``shadowed``."""
    try:
        folded = fold_surface(events)
    except (SurfaceError, ValueError, TypeError) as error:
        raise SessionQueryError(
            f"invalid session surface: {error}",
            "SESSION_QUERY_INVALID_SURFACE",
        ) from error
    result: dict[int, SessionEventSurface] = {}
    for seq in folded.nodes:
        result[int(seq)] = "current"
    for replacement in folded.replacements:
        for seq in replacement.shadowed_seqs:
            result[int(seq)] = "shadowed"
    return result


def build_session_event_records(
    session_id: str,
    events: Sequence[Any],
) -> list[SessionEventRecord]:
    """Project a raw log into lightweight surface-aware event records in ascending seq order."""
    surface_by_seq = classify_surface(events)
    records: list[SessionEventRecord] = []
    for event in events:
        seq = int(getattr(event, "seq", 0))
        records.append(
            SessionEventRecord(
                sessionId=session_id,
                seq=seq,
                type=str(getattr(event, "type", "")),
                time=int(getattr(event, "time", 0)),
                surface=surface_by_seq.get(seq, "log-only"),
            )
        )
    return records


def build_session_event_search_documents(
    session_id: str,
    events: Sequence[Any],
) -> list[SessionEventSearchDocument]:
    """Build first-party semantic documents for one complete raw event log."""
    surface_by_seq = classify_surface(events)
    documents: list[SessionEventSearchDocument] = []
    for event in events:
        text = extract_session_event_text(event)
        if not text:
            continue
        seq = int(getattr(event, "seq", 0))
        documents.append(
            SessionEventSearchDocument(
                sessionId=session_id,
                seq=seq,
                type=str(getattr(event, "type", "")),
                time=int(getattr(event, "time", 0)),
                surface=surface_by_seq.get(seq, "log-only"),
                text=text,
            )
        )
    return documents
