"""SQLite FTS5 session-query engine over the live-preferred logical session corpus.

1:1 port of DeepSeek Harness 0.2.2-rc.5:
- ``session-query/src/index.ts`` (exact reads, filters, traces, event windows)
- ``session-query/src/filters.ts`` (session & event metadata predicates)
- ``session-query-sqlite/src/schema.ts`` (derived SQLite FTS5 tables)
- ``session-query-sqlite/src/query.ts`` (request normalization, FTS quoting, snippets)
- ``session-query-sqlite/src/index.ts`` (live + persisted reconciliation & ranking)
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import sqlite3
import threading
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from dsh.contracts.events import SESSION_FORMAT_VERSION
from dsh.core.session import Session, SessionHeader
from dsh.session.persistence_jsonl import JsonlSessionStore, _inherited_event_count
from dsh.session_query.documents import (
    build_session_event_records,
    build_session_event_search_documents,
)
from dsh.session_query.errors import SESSION_QUERY_READ_WINDOW_MAX, SessionQueryError
from dsh.session_query.tracing import trace_event as _trace_event
from dsh.session_query.tracing import trace_session as _trace_session
from dsh.session_query.types import (
    SessionEventRecord,
    SessionEventSearchDocument,
    SessionEventSearchHit,
    SessionEventSearchPage,
    SessionEventWindow,
    SessionLineageTrace,
    SessionRecord,
    SessionSearchHit,
    SessionSearchPage,
)

__all__ = [
    "FTS_HIGHLIGHT_END",
    "FTS_HIGHLIGHT_START",
    "SESSION_QUERY_SQLITE_APPLICATION_ID",
    "SESSION_QUERY_SQLITE_DEFAULT_LIMIT",
    "SESSION_QUERY_SQLITE_MAX_LIMIT",
    "SESSION_QUERY_SQLITE_SCHEMA_VERSION",
    "SESSION_QUERY_SQLITE_SNIPPET_CHARS",
    "SqliteSessionQueryEngine",
    "make_snippet",
    "quote_fts_data",
    "sanitize_fts_text",
]

SESSION_QUERY_SQLITE_SCHEMA_VERSION = 8
SESSION_QUERY_SQLITE_APPLICATION_ID = 0x44534851
SESSION_QUERY_SQLITE_DEFAULT_LIMIT = 20
SESSION_QUERY_SQLITE_MAX_LIMIT = 100
SESSION_QUERY_SQLITE_SNIPPET_CHARS = 240

FTS_HIGHLIGHT_START = "\uFDD0"
FTS_HIGHLIGHT_END = "\uFDD1"
_FTS_HIGHLIGHT_START_BYTES = len(FTS_HIGHLIGHT_START.encode("utf-8"))

SQLITE_PORTABLE_VARIABLE_LIMIT = 32_766
SQLITE_FTS5_OUTER_PREDICATE_LIMIT = 14

_WS_RE = re.compile(r"\s+", re.UNICODE)


def sanitize_fts_text(text: str) -> str:
    """Remove reserved marker collisions before text enters FTS5 or MATCH."""
    return (
        text.replace("\0", "\uFFFD")
        .replace(FTS_HIGHLIGHT_START, "\uFFFD")
        .replace(FTS_HIGHLIGHT_END, "\uFFFD")
    )


def quote_fts_data(query: str) -> str:
    """Quote caller text as one FTS5 phrase so query syntax remains inert data."""
    escaped = query.replace('"', '""')
    return f'"{escaped}"'


def normalize_query(value: Any) -> str:
    """Validate and normalize a full-text search query matching ``query.ts:318-336``."""
    if not isinstance(value, str):
        raise SessionQueryError("session-search query must be text", "SESSION_QUERY_INVALID_QUERY")
    if "\0" in value:
        raise SessionQueryError("session-search query must not contain NUL", "SESSION_QUERY_INVALID_QUERY")
    query = _WS_RE.sub(" ", value.strip())
    if not query:
        raise SessionQueryError(
            "session-search query must contain non-whitespace text",
            "SESSION_QUERY_INVALID_QUERY",
        )
    return sanitize_fts_text(query)


def make_snippet(marked_text: str, max_chars: int = SESSION_QUERY_SQLITE_SNIPPET_CHARS) -> str:
    """Build a whitespace-normalized excerpt no longer than ``max_chars`` code points."""
    chars: list[str] = []
    match_start: int | None = None
    for ch in marked_text:
        if ch == FTS_HIGHLIGHT_START:
            if match_start is None:
                match_start = len(chars)
            continue
        if ch == FTS_HIGHLIGHT_END:
            continue
        if ch.isspace():
            if chars and chars[-1] != " ":
                chars.append(" ")
        else:
            chars.append(ch)
    if chars and chars[-1] == " ":
        chars.pop()
    clean = "".join(chars)
    total = len(chars)
    if total <= max_chars:
        return clean
    if max_chars <= 1:
        return "…"
    matched_index = min(match_start or 0, total - 1)
    start = max(0, matched_index - (max_chars // 3))
    prefix = "…" if start > 0 else ""
    suffix = "…"
    content_length = max_chars - len(prefix) - len(suffix)
    if content_length < 1:
        start = matched_index
        suffix = ""
        content_length = max_chars - len(prefix)
    elif matched_index >= start + content_length:
        start = matched_index - content_length + 1
    end = min(total, start + content_length)
    if end == total:
        suffix = ""
        content_length = max_chars - len(prefix)
        start = max(0, end - content_length)
    end = min(total, start + content_length)
    return f"{prefix}{''.join(chars[start:end])}{suffix}"


def _assert_finite(name: str, value: Any) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise SessionQueryError(f"session {name} filter must be finite", "SESSION_QUERY_INVALID_FILTER")
    return value


def _validate_range(name: str, filt: dict[str, Any]) -> tuple[float | int | None, float | int | None]:
    lo = filt.get("from")
    hi = filt.get("to")
    lo_val = _assert_finite(f"{name} from", lo) if lo is not None else None
    hi_val = _assert_finite(f"{name} to", hi) if hi is not None else None
    if lo_val is not None and hi_val is not None and lo_val > hi_val:
        raise SessionQueryError(
            f"session {name} filter from must be less than or equal to to",
            "SESSION_QUERY_INVALID_FILTER",
        )
    return lo_val, hi_val


def _add_list(clauses: list[str], params: list[Any], column: str, values: Sequence[Any]) -> None:
    if not values:
        clauses.append("0")
        return
    if len(params) + len(values) > SQLITE_PORTABLE_VARIABLE_LIMIT:
        raise SessionQueryError(
            f"session-search request exceeds SQLite's portable {SQLITE_PORTABLE_VARIABLE_LIMIT}-variable limit",
            "SESSION_QUERY_INVALID_FILTER",
        )
    placeholders = ", ".join("?" for _ in values)
    clauses.append(f"{column} IN ({placeholders})")
    params.extend(values)


def _add_nullable_list(clauses: list[str], params: list[Any], column: str, values: Sequence[Any]) -> None:
    if not values:
        clauses.append("0")
        return
    concrete = [v for v in values if v is not None]
    parts: list[str] = []
    if concrete:
        if len(params) + len(concrete) > SQLITE_PORTABLE_VARIABLE_LIMIT:
            raise SessionQueryError(
                f"session-search request exceeds SQLite's portable {SQLITE_PORTABLE_VARIABLE_LIMIT}-variable limit",
                "SESSION_QUERY_INVALID_FILTER",
            )
        placeholders = ", ".join("?" for _ in concrete)
        parts.append(f"{column} IN ({placeholders})")
        params.extend(concrete)
    if any(v is None for v in values):
        parts.append(f"{column} IS NULL")
    clauses.append(f"({' OR '.join(parts)})")


def _add_range(clauses: list[str], params: list[Any], column: str, lo: Any, hi: Any) -> None:
    if lo is not None:
        clauses.append(f"CAST({column} AS INTEGER) >= ?")
        params.append(lo)
    if hi is not None:
        clauses.append(f"CAST({column} AS INTEGER) <= ?")
        params.append(hi)


def build_session_where(filters: Sequence[dict[str, Any]]) -> tuple[str, list[Any], int]:
    """Compile logical-session predicates matching ``session-query-sqlite/src/query.ts:145-186``."""
    clauses: list[str] = []
    params: list[Any] = []
    for filt in filters:
        kind = filt.get("kind")
        if kind == "id":
            vals = list(filt.get("values") or ())
            _add_list(clauses, params, "session_id", vals)
        elif kind == "cwd":
            vals = list(filt.get("values") or ())
            _add_nullable_list(clauses, params, "cwd", vals)
        elif kind == "created-at":
            lo, hi = _validate_range("created-at", filt)
            _add_range(clauses, params, "created_at", lo, hi)
        elif kind == "parent":
            vals = list(filt.get("values") or ())
            _add_nullable_list(clauses, params, "parent_session", vals)
        elif kind == "availability":
            vals = list(dict.fromkeys(filt.get("values") or ()))
            for v in vals:
                if v not in ("live", "persisted"):
                    raise SessionQueryError(
                        f'session availability filter contains unknown value "{v}"',
                        "SESSION_QUERY_INVALID_FILTER",
                    )
            if not vals:
                clauses.append("0")
            elif len(vals) == 1:
                clauses.append("live = 1" if vals[0] == "live" else "persisted = 1")
        else:
            raise SessionQueryError(
                f'session filter contains unknown kind "{kind}"',
                "SESSION_QUERY_INVALID_FILTER",
            )
    if len(clauses) > SQLITE_FTS5_OUTER_PREDICATE_LIMIT:
        raise SessionQueryError(
            f"session-search request exceeds SQLite FTS5 outer-predicate budget of {SQLITE_FTS5_OUTER_PREDICATE_LIMIT}",
            "SESSION_QUERY_INVALID_FILTER",
        )
    return " AND ".join(clauses), params, len(clauses)


def build_event_where(filters: Sequence[dict[str, Any]]) -> tuple[str, list[Any], int]:
    """Compile event metadata predicates matching ``session-query-sqlite/src/query.ts:193-216``."""
    clauses: list[str] = []
    params: list[Any] = []
    for filt in filters:
        kind = filt.get("kind")
        if kind == "seq":
            lo, hi = _validate_range("seq", filt)
            _add_range(clauses, params, "seq", lo, hi)
        elif kind == "time":
            lo, hi = _validate_range("time", filt)
            _add_range(clauses, params, "time", lo, hi)
        elif kind == "type":
            vals = list(filt.get("values") or ())
            _add_list(clauses, params, "type", vals)
        elif kind == "surface":
            vals = list(filt.get("values") or ())
            for v in vals:
                if v not in ("current", "shadowed", "log-only"):
                    raise SessionQueryError(
                        f'session surface filter contains unknown value "{v}"',
                        "SESSION_QUERY_INVALID_FILTER",
                    )
            _add_list(clauses, params, "surface", vals)
        elif kind == "text":
            raise SessionQueryError(
                "session-search metadata filters do not accept text clauses",
                "SESSION_QUERY_INVALID_FILTER",
            )
        else:
            raise SessionQueryError(
                f'session filter contains unknown kind "{kind}"',
                "SESSION_QUERY_INVALID_FILTER",
            )
    if len(clauses) > SQLITE_FTS5_OUTER_PREDICATE_LIMIT:
        raise SessionQueryError(
            f"session-search request exceeds SQLite FTS5 outer-predicate budget of {SQLITE_FTS5_OUTER_PREDICATE_LIMIT}",
            "SESSION_QUERY_INVALID_FILTER",
        )
    return " AND ".join(clauses), params, len(clauses)


def _selected_documents_sql() -> str:
    return """WITH candidates AS (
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
        0 AS live,
        1 AS persisted,
        CAST(pd.seq AS INTEGER) AS seq,
        pd.type AS type,
        CAST(pd.time AS INTEGER) AS time,
        pd.surface AS surface,
        highlight(persisted_docs, 0, ?, ?) AS marked_text,
        CAST(pd.codepoint_length AS INTEGER) AS document_length
      FROM persisted_docs AS pd
      JOIN persisted_sessions AS ps ON ps.id = pd.session_id
      WHERE persisted_docs MATCH ?
        AND ? = 1
        AND NOT EXISTS (SELECT 1 FROM temp.live_sessions AS ls WHERE ls.id = pd.session_id)
      UNION ALL
      SELECT
        ld.session_id AS session_id,
        ls.version AS version,
        ls.created_at AS created_at,
        ls.cwd AS cwd,
        ls.parent_session AS parent_session,
        ls.seed_length AS seed_length,
        ls.delegation_depth AS delegation_depth,
        ls.agent_preset AS agent_preset,
        ls.title AS title,
        1 AS live,
        CASE WHEN ? = 1 THEN ls.persisted ELSE 0 END AS persisted,
        CAST(ld.seq AS INTEGER) AS seq,
        ld.type AS type,
        CAST(ld.time AS INTEGER) AS time,
        ld.surface AS surface,
        highlight(live_docs, 0, ?, ?) AS marked_text,
        CAST(ld.codepoint_length AS INTEGER) AS document_length
      FROM temp.live_docs AS ld
      JOIN temp.live_sessions AS ls ON ls.id = ld.session_id
      WHERE live_docs MATCH ?
    ), matched AS (
      SELECT *,
        (
          length(CAST(marked_text AS BLOB))
          - length(CAST(replace(marked_text, ?, '') AS BLOB))
        ) / ? AS match_count
      FROM candidates
    )"""


def _selected_documents_params(query: str, persistence_visible: bool) -> list[Any]:
    expr = quote_fts_data(query)
    visible = 1 if persistence_visible else 0
    return [
        FTS_HIGHLIGHT_START,
        FTS_HIGHLIGHT_END,
        expr,
        visible,
        visible,
        FTS_HIGHLIGHT_START,
        FTS_HIGHLIGHT_END,
        expr,
        FTS_HIGHLIGHT_START,
        _FTS_HIGHLIGHT_START_BYTES,
    ]


def _row_header(row: sqlite3.Row) -> SessionHeader:
    return SessionHeader(
        id=str(row["session_id"]),
        version=int(row["version"] or SESSION_FORMAT_VERSION),
        createdAt=int(row["created_at"] or 0),
        cwd=row["cwd"],
        parentSession=row["parent_session"],
        isSeeded=row["seed_length"] is not None,
        delegationDepth=int(row["delegation_depth"]) if row["delegation_depth"] is not None else 0,
        agentPreset=row["agent_preset"],
        title=row["title"] if "title" in row.keys() else None,
    )


def _header_bindings(header: SessionHeader, inherited_count: int) -> tuple[Any, ...]:
    return (
        header.id,
        header.version,
        header.createdAt,
        header.cwd,
        header.parentSession,
        inherited_count if header.isSeeded else None,
        header.delegationDepth,
        header.agentPreset,
        header.title,
    )


def _live_fingerprint(session: Session) -> str:
    events = session.events
    payload = {
        "header": session.header.to_dict(),
        "len": len(events),
        "lastSeq": session.last_seq,
        "replaceGen": session.surface.replace_generation,
        "contentGen": session.surface.content_generation,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _matches_session_filters(record: SessionRecord, filters: Sequence[dict[str, Any]]) -> bool:
    for filt in filters:
        kind = filt.get("kind")
        if kind == "id":
            if record.header.id not in (filt.get("values") or ()):
                return False
        elif kind == "cwd":
            if record.header.cwd not in (filt.get("values") or ()):
                return False
        elif kind == "created-at":
            lo, hi = _validate_range("created-at", filt)
            if lo is not None and record.header.createdAt < lo:
                return False
            if hi is not None and record.header.createdAt > hi:
                return False
        elif kind == "parent":
            if record.header.parentSession not in (filt.get("values") or ()):
                return False
        elif kind == "availability":
            vals = list(filt.get("values") or ())
            if not any((v == "live" and record.live) or (v == "persisted" and record.persisted) for v in vals):
                return False
        else:
            raise SessionQueryError(
                f'session filter contains unknown kind "{kind}"',
                "SESSION_QUERY_INVALID_FILTER",
            )
    return True


class SqliteSessionQueryEngine:
    """Combined live-preferred session-query service with SQLite FTS5 event search.

    1:1 port of DeepSeek Harness 0.2.2-rc.5 ``SqliteSessionQueryEngine``.
    """

    def __init__(
        self,
        db_path: Path | str,
        *,
        store: JsonlSessionStore | None = None,
        live_provider: Callable[[], Sequence[Session]] | None = None,
        default_limit: int = SESSION_QUERY_SQLITE_DEFAULT_LIMIT,
        max_limit: int = SESSION_QUERY_SQLITE_MAX_LIMIT,
        snippet_chars: int = SESSION_QUERY_SQLITE_SNIPPET_CHARS,
        read_window_max: int = SESSION_QUERY_READ_WINDOW_MAX,
    ) -> None:
        self._db_path = str(db_path)
        self._store = store
        self._live_provider = live_provider
        self.default_limit = default_limit
        self.max_limit = max_limit
        self.snippet_chars = snippet_chars
        self.read_window_max = read_window_max
        self._instance = str(uuid.uuid4())
        self._lock = threading.RLock()
        self._global_generation = 0
        self._local_generation = 0
        self._conn = self._open_db(self._db_path)

    def _open_db(self, db_path: str) -> sqlite3.Connection:
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        app_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
        user_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        existing_tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT GLOB 'sqlite_*' ORDER BY name"
            ).fetchall()
        ]
        # Reset old derived schemas (either older schema version or legacy session_meta/session_docs).
        if (
            (app_id == SESSION_QUERY_SQLITE_APPLICATION_ID and user_ver != SESSION_QUERY_SQLITE_SCHEMA_VERSION)
            or (app_id == 0 and existing_tables and set(existing_tables).issubset({
                "session_meta", "session_docs", "session_docs_data", "session_docs_idx",
                "session_docs_content", "session_docs_docsize", "session_docs_config",
            }))
        ):
            for name in existing_tables:
                quoted = '"' + name.replace('"', '""') + '"'
                conn.execute(f"DROP TABLE IF EXISTS {quoted}")
            conn.execute("PRAGMA user_version = 0")

        if db_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(f"PRAGMA application_id = {SESSION_QUERY_SQLITE_APPLICATION_ID}")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS search_state (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                global_generation INTEGER NOT NULL
            )
            """
        )
        conn.execute("INSERT OR IGNORE INTO search_state (singleton, global_generation) VALUES (1, 0)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS persisted_sessions (
                id TEXT PRIMARY KEY,
                version INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                cwd TEXT,
                parent_session TEXT,
                seed_length INTEGER,
                delegation_depth INTEGER,
                agent_preset TEXT,
                title TEXT,
                revision TEXT NOT NULL,
                generation INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS persisted_docs USING fts5(
                text,
                session_id UNINDEXED,
                seq UNINDEXED,
                type UNINDEXED,
                time UNINDEXED,
                surface UNINDEXED,
                codepoint_length UNINDEXED,
                tokenize = 'unicode61'
            )
            """
        )
        conn.execute(f"PRAGMA user_version = {SESSION_QUERY_SQLITE_SCHEMA_VERSION}")
        conn.execute(
            """
            CREATE TEMP TABLE IF NOT EXISTS live_sessions (
                id TEXT PRIMARY KEY,
                version INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                cwd TEXT,
                parent_session TEXT,
                seed_length INTEGER,
                delegation_depth INTEGER,
                agent_preset TEXT,
                title TEXT,
                fingerprint TEXT NOT NULL,
                persisted INTEGER NOT NULL CHECK (persisted IN (0, 1)),
                generation INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS temp.live_docs USING fts5(
                text,
                session_id UNINDEXED,
                seq UNINDEXED,
                type UNINDEXED,
                time UNINDEXED,
                surface UNINDEXED,
                codepoint_length UNINDEXED,
                tokenize = 'unicode61'
            )
            """
        )
        conn.commit()
        row = conn.execute("SELECT global_generation FROM search_state WHERE singleton = 1").fetchone()
        self._global_generation = int(row["global_generation"]) if row else 0
        self._local_generation = self._global_generation
        return conn

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    # -- live/persisted corpus helpers ------------------------------------

    def _live_map(self) -> dict[str, Session]:
        sessions: dict[str, Session] = {}
        if self._store is not None:
            for session in self._store.live_sessions():
                sessions[session.id] = session
        if self._live_provider is not None:
            for session in self._live_provider():
                sessions[session.id] = session
        return sessions

    def _load_logical_session(self, session_id: str) -> tuple[SessionHeader, list[Any], int]:
        live = self._live_map().get(session_id)
        if live is not None:
            events = list(live.events)
            return live.header, events, _inherited_event_count(live.header, events)
        if self._store is not None:
            try:
                return self._store.read_cold_log(session_id)
            except Exception as error:
                if error.__class__.__name__ == "SessionNotFoundError":
                    raise SessionQueryError(
                        f'session "{session_id}" not found',
                        "SESSION_QUERY_SESSION_NOT_FOUND",
                    ) from error
                raise SessionQueryError(
                    f'session "{session_id}" could not be read: {error}',
                    "SESSION_QUERY_PERSISTENCE_FAILED",
                ) from error
        raise SessionQueryError(f'session "{session_id}" not found', "SESSION_QUERY_SESSION_NOT_FOUND")

    def list_sessions(self) -> list[SessionRecord]:
        """List the complete logical corpus using live-preferred records, newest first."""
        live = self._live_map()
        persisted_by_id: dict[str, SessionHeader] = {}
        if self._store is not None:
            for snap in self._store.list_persisted_snapshots():
                persisted_by_id[snap["id"]] = snap["header"]
        records: list[SessionRecord] = []
        all_ids = set(live.keys()) | set(persisted_by_id.keys())
        for sid in all_ids:
            is_live = sid in live
            is_persisted = sid in persisted_by_id
            header = live[sid].header if is_live else persisted_by_id[sid]
            records.append(SessionRecord(header=header, live=is_live, persisted=is_persisted))
        records.sort(key=lambda r: (r.header.createdAt, r.header.id), reverse=True)
        return records

    def filter_sessions(self, filters: Sequence[dict[str, Any]]) -> list[SessionRecord]:
        """Filter the complete logical corpus with provider-independent predicates."""
        return [record for record in self.list_sessions() if _matches_session_filters(record, filters)]

    def read_session(self, session_id: str) -> tuple[SessionHeader, list[Any], int]:
        """Read one complete live-preferred raw session log."""
        return self._load_logical_session(session_id)

    def read_title(self, session_id: str) -> str | None:
        """Read the latest title for one logical session."""
        header, events, _ = self._load_logical_session(session_id)
        if header.title:
            return header.title
        for event in reversed(events):
            if getattr(event, "type", None) == "session/title":
                title = getattr(getattr(event, "data", None), "title", None)
                if isinstance(title, str) and title.strip():
                    return title.strip()
        return None

    def list_events(self, session_id: str) -> list[SessionEventRecord]:
        """List lightweight surface-aware raw-log event records in ascending seq order."""
        _header, events, _ = self._load_logical_session(session_id)
        return build_session_event_records(session_id, events)

    def trace_session(self, session_id: str) -> SessionLineageTrace:
        """Trace known ancestry and descendants for one logical session."""
        return _trace_session(self.list_sessions(), session_id)

    def trace_event(self, session_id: str, seq: int) -> Any:
        """Trace one event's direct positional replacements and cited source events."""
        header, events, _ = self._load_logical_session(session_id)
        return _trace_event(session_id, header, events, seq)

    def read_event(
        self,
        session_id: str,
        seq: int,
        *,
        before: int = 0,
        after: int = 0,
    ) -> SessionEventWindow:
        """Read one full unabridged event plus bounded raw-log context window."""
        for name, val in (("before", before), ("after", after)):
            if isinstance(val, bool) or not isinstance(val, int) or val < 0 or val > self.read_window_max:
                raise SessionQueryError(
                    f"{name} must be an integer between 0 and {self.read_window_max}",
                    "SESSION_QUERY_INVALID_WINDOW",
                )
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise SessionQueryError("seq must be a non-negative integer", "SESSION_QUERY_INVALID_FILTER")
        header, events, inherited = self._load_logical_session(session_id)
        if seq >= len(events) or int(getattr(events[seq], "seq", -1)) != seq:
            raise SessionQueryError(
                f'session "{session_id}" has no event at seq {seq}',
                "SESSION_QUERY_EVENT_NOT_FOUND",
            )
        start_seq = max(0, seq - before)
        end_seq = min(len(events) - 1, seq + after)
        return SessionEventWindow(
            session=header,
            inheritedEventCount=inherited,
            target=events[seq],
            events=list(events[start_seq : end_seq + 1]),
            startSeq=start_seq,
            endSeq=end_seq,
        )

    # -- reconciliation ---------------------------------------------------

    def reconcile(self, *, force_persisted: bool = False) -> int:
        """Reconcile SQLite FTS5 tables against live sessions and persisted logs.

        Automatically picks up ``.jsonl`` and ``.jsonl.zstd`` logs across 1-level
        and 2-level directories and purges deleted sessions from the index.
        """
        with self._lock:
            return self._reconcile_locked(force_persisted=force_persisted)

    def _delete_session_locked(self, source: str, session_id: str) -> None:
        if source == "persisted":
            self._conn.execute("DELETE FROM persisted_docs WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM persisted_sessions WHERE id = ?", (session_id,))
        else:
            self._conn.execute("DELETE FROM temp.live_docs WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM temp.live_sessions WHERE id = ?", (session_id,))

    def _replace_persisted_locked(
        self,
        header: SessionHeader,
        inherited_count: int,
        documents: Sequence[SessionEventSearchDocument],
        revision: str,
        generation: int,
    ) -> None:
        self._delete_session_locked("persisted", header.id)
        self._conn.execute(
            """
            INSERT INTO persisted_sessions
                (id, version, created_at, cwd, parent_session, seed_length, delegation_depth, agent_preset, title, revision, generation)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (*_header_bindings(header, inherited_count), revision, generation),
        )
        rows = [
            (
                sanitize_fts_text(doc.text),
                doc.sessionId,
                doc.seq,
                doc.type,
                doc.time,
                doc.surface,
                len(sanitize_fts_text(doc.text)),
            )
            for doc in documents
        ]
        if rows:
            self._conn.executemany(
                """
                INSERT INTO persisted_docs (text, session_id, seq, type, time, surface, codepoint_length)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def _replace_live_locked(
        self,
        header: SessionHeader,
        inherited_count: int,
        documents: Sequence[SessionEventSearchDocument],
        fingerprint: str,
        persisted: bool,
        generation: int,
    ) -> None:
        self._delete_session_locked("live", header.id)
        self._conn.execute(
            """
            INSERT INTO temp.live_sessions
                (id, version, created_at, cwd, parent_session, seed_length, delegation_depth, agent_preset, title, fingerprint, persisted, generation)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (*_header_bindings(header, inherited_count), fingerprint, 1 if persisted else 0, generation),
        )
        rows = [
            (
                sanitize_fts_text(doc.text),
                doc.sessionId,
                doc.seq,
                doc.type,
                doc.time,
                doc.surface,
                len(sanitize_fts_text(doc.text)),
            )
            for doc in documents
        ]
        if rows:
            self._conn.executemany(
                """
                INSERT INTO temp.live_docs (text, session_id, seq, type, time, surface, codepoint_length)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def _reconcile_locked(self, *, force_persisted: bool = False) -> int:
        persisted_rows = {
            row["id"]: row
            for row in self._conn.execute("SELECT id, revision, generation FROM persisted_sessions").fetchall()
        }
        live_rows = {
            row["id"]: row
            for row in self._conn.execute(
                "SELECT id, fingerprint, persisted, generation FROM temp.live_sessions"
            ).fetchall()
        }

        live_map = self._live_map()
        persisted_snaps = (
            {snap["id"]: snap for snap in self._store.list_persisted_snapshots()}
            if self._store is not None
            else {}
        )

        persisted_deletes = [sid for sid in persisted_rows if sid not in persisted_snaps]
        persisted_changes: list[tuple[SessionHeader, int, list[SessionEventSearchDocument], str]] = []
        if self._store is not None:
            for sid, snap in persisted_snaps.items():
                existing = persisted_rows.get(sid)
                if not force_persisted and existing is not None and existing["revision"] == snap["revision"]:
                    continue
                if sid in live_map:
                    # Live session shadows persisted row until closed; keep persisted_sessions entry
                    # untouched or skip redundant cold-read while live owns it.
                    continue
                try:
                    header, events, inherited = self._store.read_cold_log(sid)
                    docs = build_session_event_search_documents(sid, events)
                    persisted_changes.append((header, inherited, docs, snap["revision"]))
                except Exception:
                    continue

        live_deletes = [sid for sid in live_rows if sid not in live_map]
        live_changes: list[tuple[SessionHeader, int, list[SessionEventSearchDocument], str, bool]] = []
        for sid, session in live_map.items():
            fp = _live_fingerprint(session)
            is_persisted = sid in persisted_snaps
            existing = live_rows.get(sid)
            if existing is not None and existing["fingerprint"] == fp and int(existing["persisted"]) == (1 if is_persisted else 0):
                continue
            events = list(session.events)
            docs = build_session_event_search_documents(sid, events)
            live_changes.append((session.header, _inherited_event_count(session.header, events), docs, fp, is_persisted))

        has_writes = bool(persisted_deletes or persisted_changes or live_deletes or live_changes)
        if has_writes:
            row = self._conn.execute("SELECT global_generation FROM search_state WHERE singleton = 1").fetchone()
            main_gen = int(row["global_generation"]) if row else 0
            local_gen = self._local_generation
            if persisted_changes or persisted_deletes:
                main_gen += 1
            for sid in persisted_deletes:
                self._delete_session_locked("persisted", sid)
            for header, inherited, docs, revision in persisted_changes:
                self._replace_persisted_locked(header, inherited, docs, revision, main_gen)
            if persisted_changes or persisted_deletes:
                self._conn.execute(
                    "UPDATE search_state SET global_generation = ? WHERE singleton = 1",
                    (main_gen,),
                )
            for sid in live_deletes:
                self._delete_session_locked("live", sid)
            for header, inherited, docs, fp, is_persisted in live_changes:
                local_gen = max(local_gen, main_gen) + 1
                self._replace_live_locked(header, inherited, docs, fp, is_persisted, local_gen)
            self._conn.commit()
            self._global_generation += 1
            self._local_generation = local_gen

        return len(persisted_snaps) + len([sid for sid in live_map if sid not in persisted_snaps])

    # -- full-text search -------------------------------------------------

    def _normalize_limit(self, limit: int | None) -> int:
        val = self.default_limit if limit is None else limit
        if isinstance(val, bool) or not isinstance(val, int) or val < 1 or val > self.max_limit:
            raise SessionQueryError(
                f"session-search limit must be an integer between 1 and {self.max_limit}",
                "SESSION_QUERY_INVALID_LIMIT",
            )
        return val

    def _encode_cursor(self, scope: str, fingerprint: str, generation: str, offset: int) -> str:
        payload = json.dumps(
            {
                "version": 1,
                "instance": self._instance,
                "scope": scope,
                "fingerprint": fingerprint,
                "generation": generation,
                "offset": offset,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")

    def _decode_cursor(self, cursor: str, scope: str, fingerprint: str, generation: str) -> int:
        try:
            padded = cursor + "=" * (-len(cursor) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        except Exception as error:
            raise SessionQueryError("session-search cursor is malformed", "SESSION_QUERY_INVALID_CURSOR") from error
        if (
            not isinstance(data, dict)
            or data.get("version") != 1
            or data.get("instance") != self._instance
            or data.get("scope") != scope
            or data.get("fingerprint") != fingerprint
            or data.get("generation") != generation
            or not isinstance(data.get("offset"), int)
            or data["offset"] < 0
        ):
            raise SessionQueryError(
                "session-search cursor is stale or does not match request",
                "SESSION_QUERY_INVALID_CURSOR",
            )
        return int(data["offset"])

    def search_sessions(
        self,
        *,
        query: str,
        session_filters: Sequence[dict[str, Any]] = (),
        event_filters: Sequence[dict[str, Any]] = (),
        limit: int | None = None,
        cursor: str | None = None,
    ) -> SessionSearchPage:
        """Search the live-preferred logical corpus and group by session (strongest matching event)."""
        norm_query = normalize_query(query)
        norm_limit = self._normalize_limit(limit)
        session_sql, session_params, session_pred_count = build_session_where(session_filters)
        event_sql, event_params, event_pred_count = build_event_where(event_filters)
        if session_pred_count + event_pred_count > SQLITE_FTS5_OUTER_PREDICATE_LIMIT:
            raise SessionQueryError(
                f"session-search request exceeds SQLite FTS5 outer-predicate budget of {SQLITE_FTS5_OUTER_PREDICATE_LIMIT}",
                "SESSION_QUERY_INVALID_FILTER",
            )
        where = " AND ".join(part for part in (session_sql, event_sql) if part)
        where_clause = f"WHERE {where}" if where else ""

        with self._lock:
            self._reconcile_locked()
            generation = str(self._global_generation)
            fp = json.dumps(
                {
                    "scope": "sessions",
                    "query": norm_query,
                    "sessionFilters": list(session_filters),
                    "eventFilters": list(event_filters),
                    "limit": norm_limit,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            offset = 0 if cursor is None else self._decode_cursor(cursor, "sessions", fp, generation)
            bindings = [
                *_selected_documents_params(norm_query, self._store is not None),
                *session_params,
                *event_params,
                norm_limit + 1,
                offset,
            ]
            sql = f"""
                {_selected_documents_sql()},
                filtered AS (
                    SELECT * FROM matched {where_clause}
                ),
                ranked AS (
                    SELECT *, ROW_NUMBER() OVER (
                        PARTITION BY session_id
                        ORDER BY match_count DESC, document_length ASC, time DESC, seq DESC
                    ) AS event_rank
                    FROM filtered
                )
                SELECT * FROM ranked
                WHERE event_rank = 1
                ORDER BY match_count DESC, document_length ASC, time DESC, session_id ASC, seq DESC
                LIMIT ? OFFSET ?
            """
            rows = self._conn.execute(sql, bindings).fetchall()

        has_more = len(rows) > norm_limit
        page_rows = rows[:norm_limit]
        items = [
            SessionSearchHit(
                header=_row_header(row),
                live=int(row["live"]) == 1,
                persisted=int(row["persisted"]) == 1,
                bestMatch=SessionEventSearchHit(
                    sessionId=str(row["session_id"]),
                    seq=int(row["seq"]),
                    type=str(row["type"]),
                    time=int(row["time"]),
                    surface=row["surface"],
                    snippet=make_snippet(str(row["marked_text"]), self.snippet_chars),
                ),
            )
            for row in page_rows
        ]
        next_cursor = (
            self._encode_cursor("sessions", fp, generation, offset + norm_limit) if has_more else None
        )
        return SessionSearchPage(items=items, nextCursor=next_cursor)

    def search_events(
        self,
        *,
        session_id: str,
        query: str,
        filters: Sequence[dict[str, Any]] = (),
        limit: int | None = None,
        cursor: str | None = None,
    ) -> SessionEventSearchPage:
        """Search events within one live-preferred logical session."""
        if not isinstance(session_id, str) or not session_id:
            raise SessionQueryError("session-search session id must be text", "SESSION_QUERY_INVALID_FILTER")
        norm_query = normalize_query(query)
        norm_limit = self._normalize_limit(limit)
        event_sql, event_params, event_pred_count = build_event_where(filters)
        if 1 + event_pred_count > SQLITE_FTS5_OUTER_PREDICATE_LIMIT:
            raise SessionQueryError(
                f"session-search request exceeds SQLite FTS5 outer-predicate budget of {SQLITE_FTS5_OUTER_PREDICATE_LIMIT}",
                "SESSION_QUERY_INVALID_FILTER",
            )
        where = " AND ".join(part for part in ("session_id = ?", event_sql) if part)

        with self._lock:
            self._reconcile_locked()
            target_header, target_gen = self._target_observation_locked(session_id)
            fp = json.dumps(
                {
                    "scope": "events",
                    "sessionId": session_id,
                    "query": norm_query,
                    "filters": list(filters),
                    "limit": norm_limit,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            offset = 0 if cursor is None else self._decode_cursor(cursor, "events", fp, target_gen)
            bindings = [
                *_selected_documents_params(norm_query, self._store is not None),
                session_id,
                *event_params,
                norm_limit + 1,
                offset,
            ]
            sql = f"""
                {_selected_documents_sql()}
                SELECT * FROM matched
                WHERE {where}
                ORDER BY match_count DESC, document_length ASC, time DESC, seq DESC
                LIMIT ? OFFSET ?
            """
            rows = self._conn.execute(sql, bindings).fetchall()

        has_more = len(rows) > norm_limit
        page_rows = rows[:norm_limit]
        items = [
            SessionEventSearchHit(
                sessionId=str(row["session_id"]),
                seq=int(row["seq"]),
                type=str(row["type"]),
                time=int(row["time"]),
                surface=row["surface"],
                snippet=make_snippet(str(row["marked_text"]), self.snippet_chars),
            )
            for row in page_rows
        ]
        next_cursor = (
            self._encode_cursor("events", fp, target_gen, offset + norm_limit) if has_more else None
        )
        return SessionEventSearchPage(session=target_header, items=items, nextCursor=next_cursor)

    def _target_observation_locked(self, session_id: str) -> tuple[SessionHeader, str]:
        live = self._conn.execute(
            """
            SELECT id AS session_id, version, created_at, cwd, parent_session,
                   seed_length, delegation_depth, agent_preset, title, generation
            FROM temp.live_sessions
            WHERE id = ?
            """,
            (session_id,),
        ).fetchone()
        if live is not None:
            return _row_header(live), f"live:{live['generation']}"
        if self._store is not None:
            persisted = self._conn.execute(
                """
                SELECT id AS session_id, version, created_at, cwd, parent_session,
                       seed_length, delegation_depth, agent_preset, title, generation
                FROM persisted_sessions
                WHERE id = ?
                """,
                (session_id,),
            ).fetchone()
            if persisted is not None:
                return _row_header(persisted), f"persisted:{persisted['generation']}"
        raise SessionQueryError(f'session "{session_id}" not found', "SESSION_QUERY_SESSION_NOT_FOUND")
