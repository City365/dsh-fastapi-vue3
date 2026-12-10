"""SQLite FTS5 session query engine and v0-to-v4 migration utilities.

1:1 port of DeepSeek Harness 0.2.2-rc.5 ``session-query`` + ``session-query-sqlite``.
"""

from .documents import (
    build_session_event_records,
    build_session_event_search_documents,
    classify_surface,
)
from .engine import (
    FTS_HIGHLIGHT_END,
    FTS_HIGHLIGHT_START,
    SESSION_QUERY_SQLITE_APPLICATION_ID,
    SESSION_QUERY_SQLITE_DEFAULT_LIMIT,
    SESSION_QUERY_SQLITE_MAX_LIMIT,
    SESSION_QUERY_SQLITE_SCHEMA_VERSION,
    SESSION_QUERY_SQLITE_SNIPPET_CHARS,
    SqliteSessionQueryEngine,
    make_snippet,
    quote_fts_data,
    sanitize_fts_text,
)
from .errors import SESSION_QUERY_READ_WINDOW_MAX, SessionQueryError
from .extraction import extract_session_event_text
from .search import (
    SCHEMA_VERSION,
    SearchHit,
    SessionSearchIndex,
    migrate_session_record,
)
from .tracing import event_records, trace_event, trace_session
from .types import (
    SessionAvailability,
    SessionEventRecord,
    SessionEventSearchDocument,
    SessionEventSearchHit,
    SessionEventSearchPage,
    SessionEventSurface,
    SessionEventTrace,
    SessionEventWindow,
    SessionLineageNode,
    SessionLineageTrace,
    SessionRecord,
    SessionSearchHit,
    SessionSearchPage,
)

__all__ = [
    "FTS_HIGHLIGHT_END",
    "FTS_HIGHLIGHT_START",
    "SCHEMA_VERSION",
    "SESSION_QUERY_READ_WINDOW_MAX",
    "SESSION_QUERY_SQLITE_APPLICATION_ID",
    "SESSION_QUERY_SQLITE_DEFAULT_LIMIT",
    "SESSION_QUERY_SQLITE_MAX_LIMIT",
    "SESSION_QUERY_SQLITE_SCHEMA_VERSION",
    "SESSION_QUERY_SQLITE_SNIPPET_CHARS",
    "SearchHit",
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
    "SessionQueryError",
    "SessionRecord",
    "SessionSearchHit",
    "SessionSearchIndex",
    "SessionSearchPage",
    "SqliteSessionQueryEngine",
    "build_session_event_records",
    "build_session_event_search_documents",
    "classify_surface",
    "event_records",
    "extract_session_event_text",
    "make_snippet",
    "migrate_session_record",
    "quote_fts_data",
    "sanitize_fts_text",
    "trace_event",
    "trace_session",
]
