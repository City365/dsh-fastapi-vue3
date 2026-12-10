"""Public record types for session-query (1:1 port of ``session-query/src/types.ts``)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from dsh.core.session import SessionHeader

SessionEventSurface = Literal["current", "shadowed", "log-only"]
SessionAvailability = Literal["live", "persisted"]


@dataclass(frozen=True)
class SessionRecord:
    """Lightweight identity and source availability for one logical session."""

    header: SessionHeader
    live: bool
    persisted: bool
    formatStatus: Literal["current", "migration-required"] = "current"


@dataclass(frozen=True)
class SessionEventRecord:
    """Lightweight metadata for one event within a logical session."""

    sessionId: str
    seq: int
    type: str
    time: int
    surface: SessionEventSurface


@dataclass(frozen=True)
class SessionEventSearchDocument(SessionEventRecord):
    """Searchable semantic document derived from one session event."""

    text: str


@dataclass(frozen=True)
class SessionEventSearchHit(SessionEventRecord):
    """One event full-text search hit with a bounded plain-text excerpt."""

    snippet: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessionId": self.sessionId,
            "seq": self.seq,
            "type": self.type,
            "time": self.time,
            "surface": self.surface,
            "snippet": self.snippet,
        }


@dataclass(frozen=True)
class SessionSearchHit:
    """One grouped cross-session hit, ranked by its strongest matching event."""

    header: SessionHeader
    live: bool
    persisted: bool
    bestMatch: SessionEventSearchHit

    def to_dict(self) -> dict[str, Any]:
        return {
            "header": self.header.to_dict(),
            "live": self.live,
            "persisted": self.persisted,
            "bestMatch": self.bestMatch.to_dict(),
        }


@dataclass(frozen=True)
class SessionSearchPage:
    """One cursor-paginated cross-session search page."""

    items: list[SessionSearchHit]
    nextCursor: str | None = None


@dataclass(frozen=True)
class SessionEventSearchPage:
    """Event-search results bound to the indexed target-session observation."""

    session: SessionHeader
    items: list[SessionEventSearchHit]
    nextCursor: str | None = None


@dataclass(frozen=True)
class SessionLineageNode:
    """Recursive descendant node in a session-lineage trace."""

    session: SessionRecord
    descendants: list[SessionLineageNode] = field(default_factory=list)


@dataclass(frozen=True)
class SessionLineageTrace:
    """Known ancestry and descendants for one logical session."""

    target: SessionRecord
    ancestors: list[SessionRecord]
    descendants: list[SessionLineageNode]
    complete: bool
    root: SessionRecord | None = None
    unresolvedParentId: str | None = None


@dataclass(frozen=True)
class SessionEventTrace:
    """Direct surface replacements and relationships to cited source events for one event."""

    session: SessionHeader
    target: SessionEventRecord
    replacedBy: int | None
    replacementChain: list[int]
    replacedEventSeqs: list[int]
    sourceEventSeqs: list[int]
    derivedEventSeqs: list[int]


@dataclass(frozen=True)
class SessionEventWindow:
    """Full target event and a bounded raw-log window."""

    session: SessionHeader
    inheritedEventCount: int
    target: Any
    events: list[Any]
    startSeq: int
    endSeq: int


__all__ = [
    "SessionAvailability",
    "SessionEventRecord",
    "SessionEventSearchDocument",
    "SessionEventSearchHit",
    "SessionEventSearchPage",
    "SessionEventSurface",
    "SessionEventTrace",
    "SessionEventWindow",
    "SessionLineageNode",
    "SessionLineageTrace",
    "SessionRecord",
    "SessionSearchHit",
    "SessionSearchPage",
]
