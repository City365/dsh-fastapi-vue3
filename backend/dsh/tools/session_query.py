"""Model-facing, workspace-authorized session-history search and read tools.

1:1 Python port of 0.2.2-rc.5 ``packages/session-query/tool-session-query``
bound to :class:`~dsh.session_query.SqliteSessionQueryEngine`:

* ``session_search`` — search prior sessions in the caller workspace.
* ``session_event_search`` — search earlier events in one authorized session.
* ``session_trace`` — trace authorized session lineage around one session.
* ``session_event_trace`` — trace replacements and source citations for one event.
* ``session_event_read`` — read one full unabridged event plus optional neighbors.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..contracts.errors import HarnessError, ToolOutputError
from ..contracts.events import dumps_event
from ..contracts.messages import TextBlock
from ..contracts.tools import GenericCallView, ToolDefinition, ToolRunContext
from ..core.session import SessionHeader
from ..session_query import (
    SessionEventSearchHit,
    SessionEventTrace,
    SessionEventWindow,
    SessionLineageNode,
    SessionLineageTrace,
    SessionQueryError,
    SessionRecord,
    SessionSearchHit,
    SqliteSessionQueryEngine,
    extract_session_event_text,
)
from .errors import ToolArgsError
from .schema import validate_json_schema

__all__ = [
    "DEFAULT_MAX_SEARCH_RESULTS",
    "DEFAULT_SEARCH_TIMEOUT_MS",
    "SESSION_QUERY_PROMPT_TEXT",
    "SESSION_QUERY_TOOL_NAMES",
    "SessionEventReadTool",
    "SessionEventSearchTool",
    "SessionEventTraceTool",
    "SessionSearchTool",
    "SessionTraceTool",
    "build_session_query_tools",
]

DEFAULT_MAX_SEARCH_RESULTS = 100
DEFAULT_SEARCH_TIMEOUT_MS = 30_000

SESSION_QUERY_PROMPT_TEXT = (
    "Use session_search to find relevant work from prior sessions, or session_event_search to search earlier "
    "events in one session. Search results are cursor-free and workspace-scoped. Follow a useful hit with "
    "session_trace, session_event_trace, or session_event_read when you need lineage, relationships, or exact data."
)

SESSION_QUERY_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "session_search",
        "session_event_search",
        "session_trace",
        "session_event_trace",
        "session_event_read",
    }
)

_ISO_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?(Z|[+-]\d{2}:\d{2})$"
)


def _norm_cwd(cwd: str | None) -> str:
    if not isinstance(cwd, str) or not cwd.strip():
        return ""
    raw = cwd.strip()
    try:
        resolved = str(Path(raw).expanduser().resolve())
    except OSError:
        resolved = raw
    return os.path.normcase(os.path.normpath(resolved))


def _format_time(ms: int) -> str:
    return (
        datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _parse_iso_ms(name: str, value: str) -> int:
    if not isinstance(value, str) or not _ISO_TS_RE.match(value):
        raise SessionQueryError(
            f"{name} must be an ISO 8601 timestamp with Z or a numeric offset",
            "SESSION_QUERY_INVALID_FILTER",
        )
    iso = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as err:
        raise SessionQueryError(f"{name}: invalid ISO 8601 timestamp", "SESSION_QUERY_INVALID_FILTER") from err
    return int(dt.timestamp() * 1000)


def _normalize_query(raw: Any) -> str:
    if not isinstance(raw, str):
        raise SessionQueryError("session-search query must be a string", "SESSION_QUERY_INVALID_QUERY")
    query = re.sub(r"\s+", " ", raw.strip())
    if not query:
        raise SessionQueryError(
            "session-search query must contain non-whitespace text",
            "SESSION_QUERY_INVALID_QUERY",
        )
    if "\0" in query:
        raise SessionQueryError(
            "session-search query must not contain NUL",
            "SESSION_QUERY_INVALID_QUERY",
        )
    return query


def _assert_non_negative_int(name: str, value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise SessionQueryError(f"{name} must be a non-negative integer", "SESSION_QUERY_INVALID_FILTER")
    return value


def _assert_non_empty_list(name: str, value: Any) -> list[Any]:
    if not isinstance(value, list) or len(value) == 0:
        raise SessionQueryError(f"{name} must be a non-empty array", "SESSION_QUERY_INVALID_FILTER")
    return value


def _build_event_filters(
    *,
    seq_from: Any = None,
    seq_to: Any = None,
    time_from: Any = None,
    time_to: Any = None,
    event_types: Any = None,
    surfaces: Any = None,
) -> list[dict[str, Any]]:
    filters: list[dict[str, Any]] = []
    lo_seq = _assert_non_negative_int("seq_from", seq_from) if seq_from is not None else None
    hi_seq = _assert_non_negative_int("seq_to", seq_to) if seq_to is not None else None
    if lo_seq is not None and hi_seq is not None and lo_seq > hi_seq:
        raise SessionQueryError(
            "sequence range from must be less than or equal to to",
            "SESSION_QUERY_INVALID_FILTER",
        )
    if lo_seq is not None or hi_seq is not None:
        filt: dict[str, Any] = {"kind": "seq"}
        if lo_seq is not None:
            filt["from"] = lo_seq
        if hi_seq is not None:
            filt["to"] = hi_seq
        filters.append(filt)

    lo_t = _parse_iso_ms("time_from", time_from) if time_from is not None else None
    hi_t = _parse_iso_ms("time_to", time_to) if time_to is not None else None
    if lo_t is not None and hi_t is not None and lo_t > hi_t:
        raise SessionQueryError(
            "time range from must be less than or equal to to",
            "SESSION_QUERY_INVALID_FILTER",
        )
    if lo_t is not None or hi_t is not None:
        tfilt: dict[str, Any] = {"kind": "time"}
        if lo_t is not None:
            tfilt["from"] = lo_t
        if hi_t is not None:
            tfilt["to"] = hi_t
        filters.append(tfilt)

    if event_types is not None:
        filters.append({"kind": "type", "values": list(_assert_non_empty_list("event_types", event_types))})
    if surfaces is not None:
        filters.append({"kind": "surface", "values": list(_assert_non_empty_list("surfaces", surfaces))})
    return filters


def _unauthorized() -> HarnessError:
    return HarnessError(
        "target session is not authorized in the caller workspace",
        "SESSION_QUERY_TOOL_UNAUTHORIZED",
    )


def _caller_header(engine: SqliteSessionQueryEngine, exec_ctx: ToolRunContext) -> SessionHeader:
    session_id = getattr(exec_ctx, "session_id", None)
    if not isinstance(session_id, str) or not session_id:
        raise HarnessError(
            "session query tools require an agent-bound caller",
            "SESSION_QUERY_TOOL_MISSING_AGENT",
        )
    try:
        header, _events, _inherited = engine.read_session(session_id)
    except SessionQueryError as err:
        raise HarnessError(
            "session query tools require an agent-bound caller",
            "SESSION_QUERY_TOOL_MISSING_AGENT",
        ) from err
    return header


def _header_authorized(header: SessionHeader, caller: SessionHeader) -> bool:
    if header.id == caller.id:
        return _norm_cwd(header.cwd) == _norm_cwd(caller.cwd)
    if not caller.cwd:
        return False
    return _norm_cwd(header.cwd) == _norm_cwd(caller.cwd)


def _authorize_target(engine: SqliteSessionQueryEngine, caller: SessionHeader, target_id: str) -> None:
    if target_id == caller.id:
        return
    if not caller.cwd:
        raise _unauthorized()
    records = engine.filter_sessions(
        [
            {"kind": "id", "values": [target_id]},
            {"kind": "cwd", "values": [caller.cwd]},
        ]
    )
    if len(records) != 1 or not _header_authorized(records[0].header, caller):
        raise _unauthorized()


def _authorize_session_ids(
    engine: SqliteSessionQueryEngine,
    caller: SessionHeader,
    ids: Sequence[str],
) -> set[str]:
    unique = list(dict.fromkeys(ids))
    authorized: set[str] = set()
    if caller.id in unique:
        authorized.add(caller.id)
    other = [sid for sid in unique if sid != caller.id]
    if not caller.cwd or not other:
        return authorized
    records = engine.filter_sessions(
        [
            {"kind": "id", "values": other},
            {"kind": "cwd", "values": [caller.cwd]},
        ]
    )
    for rec in records:
        if rec.header.id in other and _header_authorized(rec.header, caller):
            authorized.add(rec.header.id)
    return authorized


def _open_step_start_seq(engine: SqliteSessionQueryEngine, session_id: str) -> int | None:
    try:
        _header, events, _inherited = engine.read_session(session_id)
    except SessionQueryError:
        return None
    open_seq: int | None = None
    for ev in events:
        etype = getattr(ev, "type", None) if not isinstance(ev, dict) else ev.get("type")
        seq = getattr(ev, "seq", None) if not isinstance(ev, dict) else ev.get("seq")
        if etype == "step/start" and isinstance(seq, int):
            open_seq = seq
        elif etype in ("step/end", "turn/end"):
            open_seq = None
    return open_seq


def _read_title_safe(engine: SqliteSessionQueryEngine, session_id: str) -> str:
    try:
        title = engine.read_title(session_id)
    except Exception:  # noqa: BLE001 - title lookup failure degrades to untitled
        return "untitled"
    return title if isinstance(title, str) and title.strip() else "untitled"


def _availability_text(live: bool, persisted: bool) -> str:
    parts = [p for p in ("live" if live else None, "persisted" if persisted else None) if p]
    return ", ".join(parts) if parts else "unavailable"


def _seq_list(values: Sequence[int]) -> str:
    return ", ".join(str(v) for v in values) if values else "none"


def _dump_event(event: Any) -> dict[str, Any]:
    if isinstance(event, dict):
        return dict(event)
    if hasattr(event, "model_dump"):
        return dumps_event(event)
    return {}


def _format_session_search(
    engine: SqliteSessionQueryEngine,
    hits: Sequence[SessionSearchHit],
    capped: bool,
    authorized_parents: set[str],
) -> str:
    if not hits:
        return "No prior session matches found."
    lines = [f"Session search results ({len(hits)}):"]
    for idx, hit in enumerate(hits, start=1):
        sid = hit.header.id
        title = _read_title_safe(engine, sid)
        parent_id = hit.header.parentSession
        if parent_id is None:
            parent = "root"
        elif parent_id in authorized_parents:
            parent = parent_id
        else:
            parent = "[outside workspace]"
        avail = _availability_text(hit.live, hit.persisted)
        bm = hit.bestMatch
        lines.extend(
            [
                "",
                f"{idx}. Session {sid} — {title}",
                f"   Created: {_format_time(hit.header.createdAt)}",
                f"   Parent: {parent}",
                f"   Availability: {avail}",
                f"   Best match: seq {bm.seq} | {bm.type} | {bm.surface} | {_format_time(bm.time)}",
                f"   Snippet: {bm.snippet}",
            ]
        )
    if capped:
        lines.extend(["", "Result cap reached. Narrow the query or add filters to find additional matches."])
    return "\n".join(lines)


def _format_event_search(
    session_id: str,
    title: str,
    hits: Sequence[SessionEventSearchHit],
    capped: bool,
) -> str:
    lines = [f"Session {session_id} — {title}"]
    if not hits:
        lines.extend(["", "No prior event matches found."])
        return "\n".join(lines)
    lines.extend(["", f"Event search results ({len(hits)}):"])
    for idx, hit in enumerate(hits, start=1):
        lines.extend(
            [
                f"{idx}. seq {hit.seq} | {hit.type} | {hit.surface} | {_format_time(hit.time)}",
                f"   Snippet: {hit.snippet}",
            ]
        )
    if capped:
        lines.extend(["", "Result cap reached. Narrow the query or add filters to find additional matches."])
    return "\n".join(lines)


def _format_session_trace(
    engine: SqliteSessionQueryEngine,
    trace: SessionLineageTrace,
    caller: SessionHeader,
) -> str:
    ancestors: list[SessionRecord] = []
    ancestor_boundary = False
    for anc in trace.ancestors:
        if not _header_authorized(anc.header, caller):
            ancestor_boundary = True
            break
        ancestors.append(anc)
    if len(ancestors) == len(trace.ancestors) and not trace.complete:
        ancestor_boundary = True

    lines = [
        f"Session {trace.target.header.id} — {_read_title_safe(engine, trace.target.header.id)}",
        f"Created: {_format_time(trace.target.header.createdAt)}",
        f"Availability: {_availability_text(trace.target.live, trace.target.persisted)}",
        "",
        "Ancestors (nearest first):",
    ]
    if not ancestors and not ancestor_boundary:
        lines.append("- none (target is a root session)")
    for anc in ancestors:
        lines.append(
            f"- {anc.header.id} — {_read_title_safe(engine, anc.header.id)} "
            f"| {_format_time(anc.header.createdAt)} | {_availability_text(anc.live, anc.persisted)}"
        )
    if ancestor_boundary:
        lines.append("- [outside workspace boundary]")

    lines.extend(["", "Descendants:"])

    def render_nodes(nodes: Sequence[SessionLineageNode], depth: int) -> None:
        indent = "  " * depth
        for node in nodes:
            if not _header_authorized(node.session.header, caller):
                lines.append(f"{indent}- [outside workspace subtree]")
                continue
            rec = node.session
            lines.append(
                f"{indent}- {rec.header.id} — {_read_title_safe(engine, rec.header.id)} "
                f"| {_format_time(rec.header.createdAt)} | {_availability_text(rec.live, rec.persisted)}"
            )
            render_nodes(node.descendants, depth + 1)

    if not trace.descendants:
        lines.append("- none")
    else:
        render_nodes(trace.descendants, 0)
    return "\n".join(lines)


def _format_event_trace(session_id: str, title: str, trace: SessionEventTrace) -> str:
    t = trace.target
    return "\n".join(
        [
            f"Session {session_id} — {title}",
            f"Target: seq {t.seq} | {t.type} | {t.surface} | {_format_time(t.time)}",
            f"Replaced by: {trace.replacedBy if trace.replacedBy is not None else 'none'}",
            f"Replacement chain: {_seq_list(trace.replacementChain)}",
            f"Events replaced by target: {_seq_list(trace.replacedEventSeqs)}",
            f"Events cited directly as sources: {_seq_list(trace.sourceEventSeqs)}",
            f"Direct derived events: {_seq_list(trace.derivedEventSeqs)}",
        ]
    )


def _format_neighbor(event: Any) -> str:
    text = extract_session_event_text(event)
    raw = _dump_event(event)
    seq = raw.get("seq", 0)
    etype = raw.get("type", "")
    etime = int(raw.get("time") or 0)
    head = f"- seq {seq} | {etype} | {_format_time(etime)}"
    if not text:
        return f"{head} | (no semantic text)"
    indented = text.replace("\n", "\n  ")
    return f"{head}\n  {indented}"


def _format_event_read(session_id: str, title: str, window: SessionEventWindow) -> str:
    target_raw = _dump_event(window.target)
    target_seq = int(target_raw.get("seq") or 0)
    before = [ev for ev in window.events if int(_dump_event(ev).get("seq") or 0) < target_seq]
    after = [ev for ev in window.events if int(_dump_event(ev).get("seq") or 0) > target_seq]
    lines = [
        f"Session {session_id} — {title}",
        f"Target event seq {target_seq}:",
        "```json",
        json.dumps(target_raw, ensure_ascii=False, indent=2),
        "```",
    ]
    if before:
        lines.extend(["", "Before:"])
        for ev in before:
            lines.append(_format_neighbor(ev))
    if after:
        lines.extend(["", "After:"])
        for ev in after:
            lines.append(_format_neighbor(ev))
    return "\n".join(lines)


class _SessionQueryToolBase(ToolDefinition):
    result_card = "generic"
    timeout_ms = DEFAULT_SEARCH_TIMEOUT_MS

    def __init__(
        self,
        engine: SqliteSessionQueryEngine,
        *,
        max_results: int = DEFAULT_MAX_SEARCH_RESULTS,
    ) -> None:
        self._engine = engine
        self._max_results = max_results

    def validate_args(self, args: Any) -> None:
        violations = validate_json_schema(self.parameters, args)
        if violations:
            raise ToolArgsError(violations)

    def validate_output(self, args: Any, value: Any) -> None:
        _ = args
        if not isinstance(value, str):
            raise ToolOutputError(f'tool "{self.name}" must return a string')

    def render(self, args: Any, value: Any) -> list[Any]:
        _ = args
        return [TextBlock(text=str(value))]

    def presentation_meta(self, args: Any, value: Any) -> dict[str, Any]:
        _ = args
        return {"card": "generic", "text": str(value)}


class SessionSearchTool(_SessionQueryToolBase):
    """Search prior sessions in the caller workspace."""

    name = "session_search"
    description = (
        "Search prior sessions in the caller workspace and return the strongest matching event from each session."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Literal full-text query over prior session history."},
            "session_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional session ids to include.",
            },
            "created_at_from": {
                "type": "string",
                "description": "Inclusive timezone-qualified ISO 8601 creation-time lower bound.",
            },
            "created_at_to": {
                "type": "string",
                "description": "Inclusive timezone-qualified ISO 8601 creation-time upper bound.",
            },
            "parent_session_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional direct parent session ids.",
            },
            "include_root_sessions": {
                "type": "boolean",
                "description": "Include sessions with no parent in the parent filter.",
            },
            "availability": {
                "type": "array",
                "items": {"type": "string", "enum": ["live", "persisted"]},
                "description": "Require at least one selected source availability.",
            },
            "event_seq_from": {"type": "integer", "description": "Inclusive event sequence lower bound."},
            "event_seq_to": {"type": "integer", "description": "Inclusive event sequence upper bound."},
            "event_time_from": {
                "type": "string",
                "description": "Inclusive timezone-qualified ISO 8601 event-time lower bound.",
            },
            "event_time_to": {
                "type": "string",
                "description": "Inclusive timezone-qualified ISO 8601 event-time upper bound.",
            },
            "event_types": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Event types to include.",
            },
            "event_surfaces": {
                "type": "array",
                "items": {"type": "string", "enum": ["current", "shadowed", "log-only"]},
                "description": "Event surfaces to include.",
            },
        },
        "required": ["query"],
    }

    def is_concurrency_safe(self, args: Any) -> bool:
        _ = args
        return True

    def present_call(self, args: Any) -> GenericCallView:
        return GenericCallView(
            kind="search",
            title="Search prior sessions",
            rawInput=args.get("query") if isinstance(args, dict) else None,
        )

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> str:
        caller = _caller_header(self._engine, exec_ctx)
        if not caller.cwd:
            raise HarnessError(
                "cross-session search is unavailable because the caller session has no workspace",
                "SESSION_QUERY_TOOL_UNAUTHORIZED",
            )
        query = _normalize_query(args.get("query"))

        session_filters: list[dict[str, Any]] = []
        if args.get("session_ids") is not None:
            session_filters.append(
                {"kind": "id", "values": list(_assert_non_empty_list("session_ids", args["session_ids"]))}
            )
        lo_c = _parse_iso_ms("created_at_from", args["created_at_from"]) if args.get("created_at_from") is not None else None
        hi_c = _parse_iso_ms("created_at_to", args["created_at_to"]) if args.get("created_at_to") is not None else None
        if lo_c is not None and hi_c is not None and lo_c > hi_c:
            raise SessionQueryError(
                "created_at range from must be less than or equal to to",
                "SESSION_QUERY_INVALID_FILTER",
            )
        if lo_c is not None or hi_c is not None:
            cfilt: dict[str, Any] = {"kind": "created-at"}
            if lo_c is not None:
                cfilt["from"] = lo_c
            if hi_c is not None:
                cfilt["to"] = hi_c
            session_filters.append(cfilt)
        if args.get("availability") is not None:
            session_filters.append(
                {
                    "kind": "availability",
                    "values": list(_assert_non_empty_list("availability", args["availability"])),
                }
            )

        requested_parents = args.get("parent_session_ids")
        include_roots = bool(args.get("include_root_sessions") is True)
        if requested_parents is not None or include_roots:
            parent_values: list[str | None] = []
            if requested_parents is not None:
                parent_list = list(_assert_non_empty_list("parent_session_ids", requested_parents))
                auth = _authorize_session_ids(self._engine, caller, parent_list)
                parent_values.extend(pid for pid in parent_list if pid in auth)
            if include_roots:
                parent_values.append(None)
            if not parent_values:
                return "No prior session matches found."
            session_filters.append({"kind": "parent", "values": parent_values})

        session_filters.append({"kind": "cwd", "values": [caller.cwd]})
        event_filters = _build_event_filters(
            seq_from=args.get("event_seq_from"),
            seq_to=args.get("event_seq_to"),
            time_from=args.get("event_time_from"),
            time_to=args.get("event_time_to"),
            event_types=args.get("event_types"),
            surfaces=args.get("event_surfaces"),
        )

        collected: list[SessionSearchHit] = []
        capped = False
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            page = self._engine.search_sessions(
                query=query,
                session_filters=session_filters,
                event_filters=event_filters,
                cursor=cursor,
            )
            for hit in page.items:
                if hit.header.id == caller.id or not _header_authorized(hit.header, caller):
                    continue
                if len(collected) == self._max_results:
                    capped = True
                    break
                collected.append(hit)
            if capped or page.nextCursor is None:
                break
            if page.nextCursor in seen_cursors:
                raise SessionQueryError(
                    "session-search provider repeated a continuation cursor",
                    "SESSION_QUERY_INVALID_CURSOR",
                )
            seen_cursors.add(page.nextCursor)
            cursor = page.nextCursor

        parent_ids = [h.header.parentSession for h in collected if h.header.parentSession is not None]
        auth_parents = _authorize_session_ids(self._engine, caller, parent_ids) if parent_ids else set()
        return _format_session_search(self._engine, collected, capped, auth_parents)


class SessionEventSearchTool(_SessionQueryToolBase):
    """Search prior events in one authorized session."""

    name = "session_event_search"
    description = (
        "Search prior events in one authorized session; the current session excludes the step performing this call."
    )
    parameters = {
        "type": "object",
        "properties": {
            "session_id": {"type": "string", "description": "Target session id. Omit for the current session."},
            "query": {"type": "string", "description": "Literal full-text query over the target session."},
            "seq_from": {"type": "integer", "description": "Inclusive event sequence lower bound."},
            "seq_to": {"type": "integer", "description": "Inclusive event sequence upper bound."},
            "time_from": {
                "type": "string",
                "description": "Inclusive timezone-qualified ISO 8601 event-time lower bound.",
            },
            "time_to": {
                "type": "string",
                "description": "Inclusive timezone-qualified ISO 8601 event-time upper bound.",
            },
            "event_types": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Event types to include.",
            },
            "surfaces": {
                "type": "array",
                "items": {"type": "string", "enum": ["current", "shadowed", "log-only"]},
                "description": "Event surfaces to include.",
            },
        },
        "required": ["query"],
    }

    def is_concurrency_safe(self, args: Any) -> bool:
        _ = args
        return True

    def present_call(self, args: Any) -> GenericCallView:
        return GenericCallView(
            kind="search",
            title="Search session events",
            rawInput=args.get("query") if isinstance(args, dict) else None,
        )

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> str:
        caller = _caller_header(self._engine, exec_ctx)
        target_id = args.get("session_id") or caller.id
        _authorize_target(self._engine, caller, target_id)
        query = _normalize_query(args.get("query"))

        seq_from = args.get("seq_from")
        seq_to = args.get("seq_to")
        if target_id == caller.id:
            open_step = _open_step_start_seq(self._engine, caller.id)
            if open_step is not None:
                cap = open_step - 1
                seq_to = cap if seq_to is None else min(int(seq_to), cap)
                if cap < 0 or (seq_from is not None and int(seq_from) > seq_to):
                    return _format_event_search(target_id, _read_title_safe(self._engine, target_id), [], False)

        filters = _build_event_filters(
            seq_from=seq_from,
            seq_to=seq_to,
            time_from=args.get("time_from"),
            time_to=args.get("time_to"),
            event_types=args.get("event_types"),
            surfaces=args.get("surfaces"),
        )
        collected: list[SessionEventSearchHit] = []
        capped = False
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            page = self._engine.search_events(
                session_id=target_id,
                query=query,
                filters=filters,
                cursor=cursor,
            )
            if page.session.id != target_id or not _header_authorized(page.session, caller):
                raise _unauthorized()
            for hit in page.items:
                if len(collected) == self._max_results:
                    capped = True
                    break
                collected.append(hit)
            if capped or page.nextCursor is None:
                break
            if page.nextCursor in seen_cursors:
                raise SessionQueryError(
                    "session-search provider repeated a continuation cursor",
                    "SESSION_QUERY_INVALID_CURSOR",
                )
            seen_cursors.add(page.nextCursor)
            cursor = page.nextCursor

        return _format_event_search(target_id, _read_title_safe(self._engine, target_id), collected, capped)


class SessionTraceTool(_SessionQueryToolBase):
    """Read authorized session lineage around one session."""

    name = "session_trace"
    description = (
        "Read the authorized session lineage around one session, including complete visible ancestor and "
        "descendant relationships."
    )
    parameters = {
        "type": "object",
        "properties": {
            "session_id": {"type": "string", "description": "Target session id. Omit for the current session."}
        },
    }

    def is_concurrency_safe(self, args: Any) -> bool:
        _ = args
        return True

    def present_call(self, args: Any) -> GenericCallView:
        sid = args.get("session_id") if isinstance(args, dict) else None
        return GenericCallView(
            kind="read",
            title="Trace current session" if sid is None else f"Trace session {sid}",
            rawInput=sid,
        )

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> str:
        caller = _caller_header(self._engine, exec_ctx)
        target_id = args.get("session_id") or caller.id
        _authorize_target(self._engine, caller, target_id)
        trace = self._engine.trace_session(target_id)
        if trace.target.header.id != target_id or not _header_authorized(trace.target.header, caller):
            raise _unauthorized()
        return _format_session_trace(self._engine, trace, caller)


class SessionEventTraceTool(_SessionQueryToolBase):
    """Read every direct replacement and relationship to a cited source event."""

    name = "session_event_trace"
    description = (
        "Read every direct replacement and relationship to a cited source event for one event in an authorized session."
    )
    parameters = {
        "type": "object",
        "properties": {
            "session_id": {"type": "string", "description": "Target session id. Omit for the current session."},
            "seq": {"type": "integer", "description": "Target event sequence number."},
        },
        "required": ["seq"],
    }

    def is_concurrency_safe(self, args: Any) -> bool:
        _ = args
        return True

    def present_call(self, args: Any) -> GenericCallView:
        seq = args.get("seq") if isinstance(args, dict) else None
        return GenericCallView(kind="read", title=f"Trace event {seq}", rawInput=args)

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> str:
        seq = _assert_non_negative_int("seq", args.get("seq"))
        caller = _caller_header(self._engine, exec_ctx)
        target_id = args.get("session_id") or caller.id
        _authorize_target(self._engine, caller, target_id)
        trace = self._engine.trace_event(target_id, seq)
        if trace.session.id != target_id or not _header_authorized(trace.session, caller):
            raise _unauthorized()
        return _format_event_trace(target_id, _read_title_safe(self._engine, target_id), trace)


class SessionEventReadTool(_SessionQueryToolBase):
    """Read one full unabridged event and optional neighboring raw-event summaries."""

    name = "session_event_read"
    description = (
        "Read one full unabridged event and optional neighboring raw-event summaries from an authorized session."
    )
    parameters = {
        "type": "object",
        "properties": {
            "session_id": {"type": "string", "description": "Target session id. Omit for the current session."},
            "seq": {"type": "integer", "description": "Target event sequence number."},
            "before": {
                "type": "integer",
                "description": "Number of preceding raw events to summarize. Omit for none.",
            },
            "after": {
                "type": "integer",
                "description": "Number of following raw events to summarize. Omit for none.",
            },
        },
        "required": ["seq"],
    }

    def is_concurrency_safe(self, args: Any) -> bool:
        _ = args
        return True

    def present_call(self, args: Any) -> GenericCallView:
        seq = args.get("seq") if isinstance(args, dict) else None
        return GenericCallView(kind="read", title=f"Read event {seq}", rawInput=args)

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> str:
        seq = _assert_non_negative_int("seq", args.get("seq"))
        before = _assert_non_negative_int("before", args["before"]) if args.get("before") is not None else 0
        after = _assert_non_negative_int("after", args["after"]) if args.get("after") is not None else 0
        caller = _caller_header(self._engine, exec_ctx)
        target_id = args.get("session_id") or caller.id
        _authorize_target(self._engine, caller, target_id)
        window = self._engine.read_event(target_id, seq, before=before, after=after)
        if window.session.id != target_id or not _header_authorized(window.session, caller):
            raise _unauthorized()
        return _format_event_read(target_id, _read_title_safe(self._engine, target_id), window)


def build_session_query_tools(
    engine: SqliteSessionQueryEngine,
    *,
    max_results: int = DEFAULT_MAX_SEARCH_RESULTS,
) -> tuple[ToolDefinition, ...]:
    """Build the 5 standard ``tool-session-query`` tools bound to ``engine``."""
    return (
        SessionSearchTool(engine, max_results=max_results),
        SessionEventSearchTool(engine, max_results=max_results),
        SessionTraceTool(engine, max_results=max_results),
        SessionEventTraceTool(engine, max_results=max_results),
        SessionEventReadTool(engine, max_results=max_results),
    )
