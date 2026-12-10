"""SQLite FTS5 session search facade and v0-to-v4 migration utilities.

Delegates full-text search to :class:`~dsh.session_query.engine.SqliteSessionQueryEngine`
(1:1 port of DeepSeek Harness 0.2.2-rc.5 ``session-query`` + ``session-query-sqlite``),
while retaining the :class:`SessionSearchIndex` / :class:`SearchHit` compatibility surface
for HTTP routes and existing tests.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dsh.contracts.events import SESSION_FORMAT_VERSION
from dsh.core.session import Session, SessionHeader
from dsh.session.persistence_jsonl import JsonlSessionStore
from dsh.session_query.engine import (
    SESSION_QUERY_SQLITE_SCHEMA_VERSION,
    SqliteSessionQueryEngine,
    sanitize_fts_text,
)
from dsh.session_query.errors import SessionQueryError
from dsh.session_query.types import SessionEventSearchDocument, SessionEventSearchHit

SCHEMA_VERSION = SESSION_QUERY_SQLITE_SCHEMA_VERSION


@dataclass(frozen=True)
class SearchHit:
    """One ranked session match from SQLite FTS5, including its strongest event hit."""

    sessionId: str
    title: str
    cwd: str
    snippet: str
    updatedAt: int
    rank: float = 0.0
    bestMatch: SessionEventSearchHit | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "sessionId": self.sessionId,
            "title": self.title,
            "cwd": self.cwd,
            "snippet": self.snippet,
            "updatedAt": self.updatedAt,
            "rank": self.rank,
        }
        if self.bestMatch is not None:
            payload["bestMatch"] = self.bestMatch.to_dict()
        return payload


class SessionSearchIndex:
    """SQLite FTS5 search index over sessions powered by :class:`SqliteSessionQueryEngine`."""

    def __init__(
        self,
        home: Path | str,
        *,
        store: JsonlSessionStore | None = None,
        live_provider: Callable[[], Sequence[Session]] | None = None,
    ) -> None:
        self._home = Path(home)
        self._db_path = self._home / "session_query.sqlite3"
        self._engine = SqliteSessionQueryEngine(
            self._db_path,
            store=store,
            live_provider=live_provider,
        )

    @property
    def engine(self) -> SqliteSessionQueryEngine:
        """Underlying 1:1 DSH 0.2.2-rc.5 ``SqliteSessionQueryEngine``."""
        return self._engine

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        self._engine.close()

    def index_session(
        self,
        session_id: str,
        *,
        title: str = "",
        cwd: str = "",
        content: str = "",
        updated_at: int | None = None,
    ) -> None:
        """Insert or update one manual session document (standalone index helper)."""
        ts = int(updated_at or time.time() * 1000)
        header = SessionHeader(
            id=session_id,
            version=SESSION_FORMAT_VERSION,
            createdAt=ts,
            cwd=cwd or None,
            title=title or None,
        )
        text = "\n".join(part for part in (title.strip(), content.strip()) if part)
        docs = (
            [
                SessionEventSearchDocument(
                    sessionId=session_id,
                    seq=0,
                    type="user/message",
                    time=ts,
                    surface="current",
                    text=sanitize_fts_text(text),
                )
            ]
            if text
            else []
        )
        with self._engine._lock:  # noqa: SLF001
            self._engine._replace_persisted_locked(  # noqa: SLF001
                header,
                0,
                docs,
                f"manual:{ts}",
                self._engine._global_generation + 1,  # noqa: SLF001
            )
            self._engine._conn.commit()  # noqa: SLF001
            self._engine._global_generation += 1  # noqa: SLF001

    def remove_session(self, session_id: str) -> None:
        """Remove one session from both persisted and live FTS tables."""
        with self._engine._lock:  # noqa: SLF001
            self._engine._delete_session_locked("persisted", session_id)  # noqa: SLF001
            self._engine._delete_session_locked("live", session_id)  # noqa: SLF001
            self._engine._conn.commit()  # noqa: SLF001
            self._engine._global_generation += 1  # noqa: SLF001

    def reindex_all(self, sessions_dir: Path | str) -> int:
        """Scan ``sessions_dir`` (``.jsonl`` & ``.jsonl.zstd``, 1- & 2-level layouts) and rebuild index."""
        root = Path(sessions_dir)
        if not root.is_dir():
            return 0
        if self._engine._store is None or self._engine._store.root.resolve() != root.resolve():  # noqa: SLF001
            self._engine._store = JsonlSessionStore(root)  # noqa: SLF001
        return self._engine.reconcile(force_persisted=True)

    def search(
        self,
        query: str,
        *,
        limit: int = 20,
        cwd: str | None = None,
    ) -> list[SearchHit]:
        """Full-text search across sessions, returning strongest event hit per session."""
        if not isinstance(query, str) or not query.strip():
            return []
        session_filters: list[dict[str, Any]] = []
        if cwd is not None:
            session_filters.append({"kind": "cwd", "values": [cwd]})
        try:
            # When using manual index_session() without an attached store, keep persisted_docs visible.
            has_store = self._engine._store is not None  # noqa: SLF001
            if not has_store:
                hits = self._search_manual_persisted(query, limit=limit, cwd=cwd)
                return hits
            page = self._engine.search_sessions(
                query=query,
                session_filters=session_filters,
                limit=max(1, min(limit, self._engine.max_limit)),
            )
        except SessionQueryError:
            return []
        return [
            SearchHit(
                sessionId=hit.header.id,
                title=hit.header.title or "",
                cwd=hit.header.cwd or "",
                snippet=hit.bestMatch.snippet,
                updatedAt=hit.bestMatch.time or hit.header.createdAt,
                rank=float(index),
                bestMatch=hit.bestMatch,
            )
            for index, hit in enumerate(page.items)
        ]

    def _search_manual_persisted(
        self,
        query: str,
        *,
        limit: int,
        cwd: str | None,
    ) -> list[SearchHit]:
        from dsh.session_query.engine import (
            FTS_HIGHLIGHT_END,
            FTS_HIGHLIGHT_START,
            _FTS_HIGHLIGHT_START_BYTES,
            _row_header,
            make_snippet,
            normalize_query,
            quote_fts_data,
        )

        norm_query = normalize_query(query)
        expr = quote_fts_data(norm_query)
        where_parts = ["persisted_docs MATCH ?"]
        params: list[Any] = [FTS_HIGHLIGHT_START, FTS_HIGHLIGHT_END, expr]
        if cwd is not None:
            where_parts.append("ps.cwd = ?")
            params.append(cwd)
        params.extend([FTS_HIGHLIGHT_START, _FTS_HIGHLIGHT_START_BYTES, max(1, min(limit, 100))])
        sql = f"""
            WITH candidates AS (
                SELECT
                    pd.session_id AS session_id,
                    ps.version AS version,
                    ps.created_at AS created_at,
                    ps.cwd AS cwd,
                    ps.parent_session AS parent_session,
                    ps.seed_length AS seed_length,
                    ps.delegation_depth AS delegation_depth,
                    ps.agent_preset AS agent_preset,
                    ps.title AS title,
                    CAST(pd.seq AS INTEGER) AS seq,
                    pd.type AS type,
                    CAST(pd.time AS INTEGER) AS time,
                    pd.surface AS surface,
                    highlight(persisted_docs, 0, ?, ?) AS marked_text,
                    CAST(pd.codepoint_length AS INTEGER) AS document_length
                FROM persisted_docs AS pd
                JOIN persisted_sessions AS ps ON ps.id = pd.session_id
                WHERE {' AND '.join(where_parts)}
            ), matched AS (
                SELECT *,
                    (length(CAST(marked_text AS BLOB)) - length(CAST(replace(marked_text, ?, '') AS BLOB))) / ? AS match_count
                FROM candidates
            ), ranked AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY session_id
                    ORDER BY match_count DESC, document_length ASC, time DESC, seq DESC
                ) AS event_rank
                FROM matched
            )
            SELECT * FROM ranked
            WHERE event_rank = 1
            ORDER BY match_count DESC, document_length ASC, time DESC, session_id ASC, seq DESC
            LIMIT ?
        """
        with self._engine._lock:  # noqa: SLF001
            rows = self._engine._conn.execute(sql, params).fetchall()  # noqa: SLF001
        out: list[SearchHit] = []
        for idx, row in enumerate(rows):
            hdr = _row_header(row)
            snippet = make_snippet(str(row["marked_text"]), self._engine.snippet_chars)
            best = SessionEventSearchHit(
                sessionId=hdr.id,
                seq=int(row["seq"]),
                type=str(row["type"]),
                time=int(row["time"]),
                surface=row["surface"],
                snippet=snippet,
            )
            out.append(
                SearchHit(
                    sessionId=hdr.id,
                    title=hdr.title or "",
                    cwd=hdr.cwd or "",
                    snippet=snippet,
                    updatedAt=best.time or hdr.createdAt,
                    rank=float(idx),
                    bestMatch=best,
                )
            )
        return out


def migrate_session_record(
    raw_header: dict[str, Any], raw_events: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Purely upgrade a legacy v0/v1/v2/v3 session record to v4 format.

    Never mutates ``raw_header`` or ``raw_events`` in place.
    """
    version = int(raw_header.get("version") or 0)
    header: dict[str, Any] = {
        "type": "session",
        "version": SESSION_FORMAT_VERSION,
        "id": str(raw_header.get("id") or "migrated-session"),
        "createdAt": int(raw_header.get("createdAt") or int(time.time() * 1000)),
        "isSeeded": bool(raw_header.get("isSeeded", False)),
        "delegationDepth": int(raw_header.get("delegationDepth") or 0),
    }
    for optional in ("cwd", "parentSession", "origin", "agentPreset"):
        val = raw_header.get(optional)
        if val is not None:
            header[optional] = val

    events: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_events):
        ev = dict(raw)
        ev["seq"] = idx if not isinstance(ev.get("seq"), int) else ev["seq"]
        ev["time"] = int(ev.get("time") or header["createdAt"])
        etype = str(ev.get("type") or "")
        if version < 2 and etype == "message/user":
            ev["type"] = "user/message"
            ev.setdefault("surfaceOp", "append")
        elif version < 2 and etype == "message/assistant":
            ev["type"] = "assistant/message"
            ev.setdefault("surfaceOp", "append")
        elif version < 3 and etype == "tool/execution":
            ev["type"] = "tool/result"
            ev.setdefault("surfaceOp", "append")
        events.append(ev)

    return header, events
