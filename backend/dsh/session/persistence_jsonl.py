"""JSONL session store: TS-compatible single-file ``session.v4.jsonl`` + sidecar index.

Physical layout, one directory per session::

    <root>/<sessionId>/session.v4.jsonl   line 1: TS header (type="session"); lines 2+: events
    <root>/<sessionId>/meta.json          mutable UI index/cache (title, model, turn/event counts)

Line 1 of ``session.v4.jsonl`` matches ``packages/session/session-persistence-jsonl/src/format.ts``
exactly: ``{type:"session", version:4, id, createdAt, isSeeded, delegationDepth, cwd?, ...}``.
Legacy directories that still store metadata in ``header.json`` without a header line in
``session.v4.jsonl`` remain readable; :meth:`export_jsonl` always outputs a TS-valid
single-file JSONL log starting with the ``type:"session"`` header line.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from itertools import chain
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel

from dsh.contracts.errors import SessionFormatError, SessionNotFoundError
from dsh.contracts.events import dumps_event, parse_event
from dsh.contracts.messages import extract_text_content
from dsh.core.session import (
    Session,
    SessionHeader,
    SessionSummary,
    build_session_header,
    now_ms,
)
from dsh.session.title import (
    TITLE_FALLBACK_MAX_BYTES,
    TITLE_MAX_BYTES,
    normalize_session_title,
    smart_title,
)

__all__ = ["JsonlSessionStore", "read_text_log", "to_ts_header_line"]

_LEGACY_HEADER_FILE = "header.json"
_META_FILE = "meta.json"
_LOG_FILE = "session.v4.jsonl"
_ZSTD_LOG_FILE = "session.v4.jsonl.zstd"
_SAFE_SEGMENT = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.")
_TITLE_SOURCES = frozenset({"user", "fallback", "llm"})


def _segment(session_id: str) -> str:
    """Encode a session id as one safe path segment.

    :param session_id: raw session identity.
    :returns: the id when it contains only safe characters, else percent-encoded.
    :raises SessionNotFoundError: when the id is empty.
    """
    if not isinstance(session_id, str) or session_id == "":
        raise SessionNotFoundError(str(session_id))
    if session_id in (".", ".."):
        return quote(session_id, safe="")
    if all(character in _SAFE_SEGMENT for character in session_id):
        return session_id
    return quote(session_id, safe="")


def to_ts_header_line(header: SessionHeader) -> dict[str, Any]:
    """Serialize one :class:`SessionHeader` into the exact TS JSONL Line-1 record.

    Matches ``packages/session/session-persistence-jsonl/src/format.ts::HeaderLine``:
    strictly keeps only the released v4 header keys (never ``title``, ``model``,
    or retired policy fields).

    :param header: validated session header.
    :returns: camelCase JSON mapping tagged ``type: "session"``.
    """
    line: dict[str, Any] = {
        "type": "session",
        "version": header.version,
        "id": header.id,
        "createdAt": header.createdAt,
        "isSeeded": header.isSeeded,
        "delegationDepth": header.delegationDepth if header.delegationDepth is not None else 0,
    }
    if header.cwd is not None:
        line["cwd"] = header.cwd
    if header.parentSession is not None:
        line["parentSession"] = header.parentSession
    if header.origin is not None:
        line["origin"] = header.origin
    if header.agentPreset is not None:
        line["agentPreset"] = header.agentPreset
    return line


def _read_text_log(path: Path) -> str:
    """Read a plaintext or multi-frame zstd-compressed JSONL session log."""
    if path.name.endswith(".zstd"):
        try:
            import zstandard  # type: ignore[import-not-found]
        except ImportError as error:
            raise SessionFormatError(
                f'cannot read compressed log "{path.name}": install the "zstandard" package'
            ) from error
        dctx = zstandard.ZstdDecompressor()
        with path.open("rb") as handle:
            with dctx.stream_reader(handle, read_across_frames=True) as reader:
                return reader.read().decode("utf-8")
    return path.read_text(encoding="utf-8")


read_text_log = _read_text_log


def _has_session_files(directory: Path) -> bool:
    return (
        (directory / _LOG_FILE).is_file()
        or (directory / _ZSTD_LOG_FILE).is_file()
        or (directory / _LEGACY_HEADER_FILE).is_file()
    )


def _iter_session_dirs(root: Path) -> list[Path]:
    """Discover session directories under both 1-level and DSH 2-level project layouts."""
    if not root.is_dir():
        return []
    found: list[Path] = []
    seen: set[Path] = set()
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        if _has_session_files(entry):
            if entry not in seen:
                seen.add(entry)
                found.append(entry)
            continue
        # Native DSH 2-level layout: <sessions>/<--project-->/<sessionId>/session.v4.jsonl[.zstd]
        try:
            children = sorted(entry.iterdir())
        except OSError:
            continue
        for sub in children:
            if sub.is_dir() and _has_session_files(sub) and sub not in seen:
                seen.add(sub)
                found.append(sub)
    return found


def _inherited_event_count(header: SessionHeader, events: list[Any]) -> int:
    """Compute exact fork-inherited prefix length from the last ``session/end-seed`` event."""
    if not header.isSeeded:
        return 0
    for event in reversed(events):
        if getattr(event, "type", None) == "session/end-seed":
            return int(getattr(event, "seq", 0)) + 1
    return 0


class JsonlSessionStore:
    """Durable session store over TS-compatible single-file JSONL logs.

    :param root: directory that owns every session directory.
    :param clock: epoch-millisecond clock used for creation timestamps.
    """

    def __init__(self, root: Path | str, *, clock: Callable[[], int] = now_ms) -> None:
        self._root = Path(root)
        self._clock = clock
        self._writers: dict[str, Any] = {}
        self._sessions: dict[str, Session] = {}
        self._models: dict[str, str] = {}
        self._routes: dict[str, dict[str, str]] = {}
        self._turn_counts: dict[str, int] = {}

    # -- paths ------------------------------------------------------------

    @property
    def root(self) -> Path:
        """The configured session root."""
        return self._root

    def _dir(self, session_id: str) -> Path:
        seg = _segment(session_id)
        direct = self._root / seg
        if _has_session_files(direct) or direct.is_dir():
            return direct
        if self._root.is_dir():
            for entry in self._root.iterdir():
                if not entry.is_dir() or _has_session_files(entry):
                    continue
                for candidate_name in (seg, session_id):
                    nested = entry / candidate_name
                    if nested.is_dir() and _has_session_files(nested):
                        return nested
        return direct

    def _log_path(self, session_id: str) -> Path:
        return self._dir(session_id) / _LOG_FILE

    def _existing_log_path(self, session_id: str) -> Path | None:
        directory = self._dir(session_id)
        plain = directory / _LOG_FILE
        if plain.is_file():
            return plain
        zstd_path = directory / _ZSTD_LOG_FILE
        if zstd_path.is_file():
            return zstd_path
        return None

    def live_sessions(self) -> list[Session]:
        """Return currently loaded live sessions in memory."""
        return list(self._sessions.values())

    def get_live(self, session_id: str) -> Session | None:
        """Return an already-loaded live session without touching disk."""
        return self._sessions.get(session_id)

    def list_persisted_snapshots(self) -> list[dict[str, Any]]:
        """Enumerate persisted session headers and revision stamps across 1- and 2-level layouts.

        Read-only: never attaches writers or mutates on-disk logs. Supports both
        ``.jsonl`` and ``.jsonl.zstd`` logs.
        """
        snapshots: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for directory in _iter_session_dirs(self._root):
            log_path = (
                directory / _LOG_FILE
                if (directory / _LOG_FILE).is_file()
                else (directory / _ZSTD_LOG_FILE if (directory / _ZSTD_LOG_FILE).is_file() else None)
            )
            legacy_path = directory / _LEGACY_HEADER_FILE
            header_record: dict[str, Any] | None = None
            revision = ""
            try:
                if log_path is not None:
                    st = log_path.stat()
                    revision = f"{log_path.name}:{st.st_mtime_ns}:{st.st_size}"
                    raw_text = _read_text_log(log_path)
                    for line in raw_text.splitlines():
                        text = line.strip()
                        if not text:
                            continue
                        parsed = json.loads(text)
                        if isinstance(parsed, dict) and parsed.get("type") == "session":
                            header_record = parsed
                        break
                if header_record is None and legacy_path.is_file():
                    st = legacy_path.stat()
                    revision = revision or f"{legacy_path.name}:{st.st_mtime_ns}:{st.st_size}"
                    parsed = json.loads(legacy_path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        header_record = parsed
                if header_record is None:
                    continue
                meta_path = directory / _META_FILE
                merged = dict(header_record)
                if meta_path.is_file():
                    try:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        if isinstance(meta, dict):
                            for key in ("title", "titleSource"):
                                if key not in merged and isinstance(meta.get(key), str):
                                    merged[key] = meta[key]
                    except (OSError, ValueError):
                        pass
                header = SessionHeader.from_dict(merged)
                if header.id in seen_ids:
                    continue
                seen_ids.add(header.id)
                snapshots.append(
                    {
                        "id": header.id,
                        "directory": directory,
                        "logPath": log_path,
                        "revision": revision,
                        "header": header,
                    }
                )
            except (ValueError, SessionFormatError, OSError):
                continue
        snapshots.sort(key=lambda item: (item["header"].createdAt, item["id"]), reverse=True)
        return snapshots

    def read_cold_log(self, session_id: str) -> tuple[SessionHeader, list[Any], int]:
        """Read a stored session header and full raw events without opening a live writer."""
        header, _model, events = self._load_from_disk(session_id)
        return header, events, _inherited_event_count(header, events)

    def _meta_path(self, session_id: str) -> Path:
        return self._dir(session_id) / _META_FILE

    def _legacy_header_path(self, session_id: str) -> Path:
        return self._dir(session_id) / _LEGACY_HEADER_FILE

    # -- store contract ---------------------------------------------------

    def create(
        self,
        *,
        cwd: str | None = None,
        model: str = "deepseek-chat",
        title: str | None = None,
        header_meta: dict[str, Any] | None = None,
        initial_events: Sequence[BaseModel] = (),
        selected_route: dict[str, str] | None = None,
    ) -> Session:
        """Create and store a fresh session with a TS-compliant Line-1 header.

        :param cwd: working directory recorded in the header.
        :param model: model identifier shown by the session list.
        :param title: optional display title.
        :param header_meta: additional header fields in camelCase.
        :param selected_route: local model selection, excluded from portable JSONL.
        :param initial_events: a complete event prefix to publish with the header.
        :returns: the created session with its log initialized.
        """
        meta = dict(header_meta or {})
        if cwd is not None:
            meta["cwd"] = cwd
        session_id = str(uuid.uuid4())
        header = build_session_header(session_id, meta, title=title, clock=self._clock)
        directory = self._dir(session_id)
        session = Session(header, initial_events)
        turn_count = sum(event.type == "turn/start" for event in initial_events)
        # Stage both files outside the listing root. Publish a whole Session
        # only after validating the prefix and writing its log and metadata.
        self._root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self._root.parent, prefix=".session-stage-") as temp:
            staged = Path(temp) / session_id
            staged.mkdir()
            with (staged / _LOG_FILE).open("w", encoding="utf-8", newline="\n") as writer:
                rows = chain((to_ts_header_line(header),), map(dumps_event, initial_events))
                for row in rows:
                    writer.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            self._write_meta(session, model=model, turn_count=turn_count,
                             event_count=len(initial_events), directory=staged, selected_route=selected_route)
            staged.rename(directory)
        if selected_route:
            self._routes[session.id] = selected_route
        self._models[session.id] = model
        self._turn_counts[session.id] = turn_count
        self._attach(session)
        self._sessions[session.id] = session
        if initial_events:
            self._backfill_title(session)
        return session

    def open(self, session_id: str) -> Session | None:
        """Load one stored session (single-file TS layout or legacy ``header.json``).

        :param session_id: identity to load.
        :returns: the session, or ``None`` when absent.
        :raises SessionFormatError: when the header or any event line is invalid.
        """
        cached = self._sessions.get(session_id)
        if cached is not None:
            return cached
        log_path = self._existing_log_path(session_id)
        legacy_path = self._legacy_header_path(session_id)
        if log_path is None and not legacy_path.is_file():
            return None
        header, model, events = self._load_from_disk(session_id)
        session = Session(header, events)
        self._models[session.id] = model or "deepseek-chat"
        self._turn_counts[session.id] = sum(
            1 for event in events if getattr(event, "type", None) == "turn/start"
        )
        self._attach(session)
        self._sessions[session.id] = session
        self._backfill_title(session)
        return session

    def _backfill_title(self, session: Session) -> None:
        """Derive a missing title from a stored first human message."""
        if session.header.title:
            return
        for event in session.events:
            if getattr(event, "type", None) == "user/message":
                self._maybe_title(session, event)
                if session.header.title:
                    return

    def get(self, session_id: str) -> Session:
        """Load one stored session or fail."""
        session = self.open(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        return session

    def list(self, *, limit: int = 50, offset: int = 0) -> list[SessionSummary]:
        """List stored sessions newest first, using sidecar index cache to avoid N+1 scans."""
        if not self._root.is_dir():
            return []
        summaries: list[SessionSummary] = []
        for entry in _iter_session_dirs(self._root):
            try:
                summaries.append(self._summary(entry))
            except (ValueError, SessionFormatError, OSError):
                continue
        summaries.sort(key=lambda item: item.createdAt, reverse=True)
        return summaries[offset : offset + limit]

    def delete(self, session_id: str) -> None:
        """Remove one stored session and its directory."""
        directory = self._dir(session_id)
        if not directory.is_dir():
            raise SessionNotFoundError(session_id)
        self._detach(session_id)
        self._sessions.pop(session_id, None)
        self._models.pop(session_id, None)
        self._routes.pop(session_id, None)
        self._turn_counts.pop(session_id, None)
        shutil.rmtree(directory)

    def export_jsonl(self, session_id: str) -> str:
        """Export one stored session as TS-compatible single-file JSONL.

        Line 1 is always the ``type: "session"`` v4 header record, followed by
        every committed event line in sequence order.

        :param session_id: identity to export.
        :returns: TS-readable JSONL text ending with a newline.
        :raises SessionNotFoundError: when the session is absent.
        """
        log_path = self._existing_log_path(session_id)
        legacy_path = self._legacy_header_path(session_id)
        if log_path is None and not legacy_path.is_file():
            raise SessionNotFoundError(session_id)
        if log_path is not None and not log_path.name.endswith(".zstd"):
            text = log_path.read_text(encoding="utf-8")
            first_line = text.split("\n", 1)[0].strip()
            if first_line:
                try:
                    parsed = json.loads(first_line)
                    if isinstance(parsed, dict) and parsed.get("type") == "session":
                        return text if text.endswith("\n") else text + "\n"
                except ValueError:
                    pass
            # Legacy header-less log: synthesize TS Line-1 header on export.
            header, _model, _events = self._load_from_disk(session_id)
            header_line = json.dumps(to_ts_header_line(header), ensure_ascii=False, separators=(",", ":"))
            if not text:
                return header_line + "\n"
            body = text if text.endswith("\n") else text + "\n"
            return header_line + "\n" + body

        header, _model, events = self._load_from_disk(session_id)
        lines = [json.dumps(to_ts_header_line(header), ensure_ascii=False, separators=(",", ":"))]
        for event in events:
            lines.append(json.dumps(dumps_event(event), ensure_ascii=False, separators=(",", ":")))
        return "\n".join(lines) + "\n"

    def close(self) -> None:
        """Flush and close every open session writer and drop the live cache."""
        for session_id in list(self._writers):
            self._detach(session_id)
        self._sessions.clear()
        self._models.clear()
        self._routes.clear()
        self._turn_counts.clear()

    def selected_route(self, session_id: str) -> dict[str, str] | None:
        """Return a local selection even before its first request is logged."""
        return self._routes.get(session_id)

    def set_model(self, session_id: str, model: str, *, route: dict[str, str] | None = None) -> None:
        """Persist a local selection before publishing it to the live agent."""
        session = self.get(session_id)
        self._write_meta(
            session,
            model=model,
            turn_count=self._turn_counts.get(session_id, 0),
            event_count=len(session.events),
            selected_route=route or {},
        )
        self._models[session_id] = model
        if route:
            self._routes[session_id] = route
        else:
            self._routes.pop(session_id, None)

    # -- header & metadata ------------------------------------------------

    def _read_meta(self, session_id: str) -> dict[str, Any]:
        for path in (self._meta_path(session_id), self._legacy_header_path(session_id)):
            if path.is_file():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        return raw
                except (OSError, ValueError):
                    continue
        return {}

    def _write_meta(
        self,
        session: Session,
        *,
        model: str,
        turn_count: int,
        event_count: int,
        updated_at: int | None = None,
        directory: Path | None = None,
        selected_route: dict[str, str] | None = None,
    ) -> None:
        log_path = directory / _LOG_FILE if directory is not None else self._existing_log_path(session.id)
        stat_result = log_path.stat() if log_path is not None and log_path.is_file() else None
        effective_updated = updated_at
        if effective_updated is None:
            if stat_result is not None and event_count > 0:
                effective_updated = int(stat_result.st_mtime * 1000)
            else:
                effective_updated = session.header.createdAt
        record: dict[str, Any] = {
            **session.header.to_dict(),
            "model": model,
            "turnCount": turn_count,
            "eventCount": event_count,
            "updatedAt": effective_updated,
        }
        route = selected_route if selected_route is not None else self._routes.get(session.id)
        if route:
            record["selectedRoute"] = route
        if stat_result is not None:
            record["logMtimeNs"] = stat_result.st_mtime_ns
            record["logSize"] = stat_result.st_size
        path = directory / _META_FILE if directory is not None else self._meta_path(session.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _load_from_disk(self, session_id: str) -> tuple[SessionHeader, str | None, list[Any]]:
        """Read header, sidecar metadata, and validated events for one session."""
        meta = self._read_meta(session_id)
        log_path = self._existing_log_path(session_id)
        header_record: dict[str, Any] | None = None
        events: list[Any] = []

        if log_path is not None:
            raw_text = _read_text_log(log_path)
            lines = raw_text.splitlines()
            first_seen = False
            for number, line in enumerate(lines, start=1):
                text = line.strip()
                if not text:
                    continue
                try:
                    raw = json.loads(text)
                except ValueError as error:
                    raise SessionFormatError(
                        f'session "{session_id}" line {number} is invalid JSON: {error}'
                    ) from error
                if not isinstance(raw, dict):
                    raise SessionFormatError(
                        f'session "{session_id}" line {number} must be a JSON object'
                    )
                if not first_seen and raw.get("type") == "session":
                    first_seen = True
                    header_record = raw
                    continue
                first_seen = True
                expected = len(events)
                if type(raw.get("seq")) is not int or raw["seq"] != expected:
                    raise SessionFormatError(
                        f'session "{session_id}" line {number} has seq {raw.get("seq")}; expected {expected}'
                    )
                try:
                    events.append(parse_event(raw))
                except ValueError as error:
                    raise SessionFormatError(
                        f'session "{session_id}" line {number} is invalid: {error}'
                    ) from error

        if header_record is None:
            legacy_path = self._legacy_header_path(session_id)
            if not legacy_path.is_file():
                raise SessionFormatError(f'session "{session_id}" has no session header')
            try:
                header_record = json.loads(legacy_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                raise SessionFormatError(
                    f'session "{session_id}" header is unreadable: {error}'
                ) from error

        # Overlay mutable UI metadata (title/titleSource) stored outside the immutable log line.
        merged = dict(header_record)
        for key in ("title", "titleSource"):
            if key not in merged and isinstance(meta.get(key), str):
                merged[key] = meta[key]

        try:
            header = SessionHeader.from_dict(merged)
        except ValueError as error:
            raise SessionFormatError(f'session "{session_id}" header is invalid: {error}') from error
        if header.id != session_id:
            raise SessionFormatError(
                f'session "{session_id}" header carries mismatched id "{header.id}"'
            )

        route = meta.get("selectedRoute")
        if isinstance(route, dict) and all(isinstance(route.get(k), str) and route[k] for k in ("provider", "model")):
            self._routes[session_id] = {
                key: route[key] for key in ("provider", "model", "reasoningEffort") if isinstance(route.get(key), str)
            }
        model = meta.get("model") if isinstance(meta.get("model"), str) else None
        if model is None:
            for event in reversed(events):
                if getattr(event, "type", None) == "request/context":
                    candidate = getattr(event.data, "model", None)
                    if isinstance(candidate, str) and candidate:
                        model = candidate
                        break
        return header, model, events

    def _summary(self, directory: Path) -> SessionSummary:
        """Build one session-list entry, serving from ``meta.json`` when fresh."""
        session_id = directory.name
        live = self._sessions.get(session_id)
        if live is not None:
            log_path = self._existing_log_path(session_id)
            updated_at = (
                int(log_path.stat().st_mtime * 1000)
                if log_path is not None and log_path.is_file() and live.events
                else live.header.createdAt
            )
            return SessionSummary(
                id=live.header.id,
                title=live.header.title,
                createdAt=live.header.createdAt,
                updatedAt=updated_at,
                cwd=live.header.cwd,
                turnCount=self._turn_counts.get(session_id, 0),
                eventCount=len(live.events),
                model=self._models.get(session_id),
                origin=live.header.origin,
                parentSession=live.header.parentSession,
            )

        log_path = self._existing_log_path(session_id)
        stat_result = log_path.stat() if log_path is not None and log_path.is_file() else None
        meta = self._read_meta(session_id)
        if (
            stat_result is not None
            and isinstance(meta.get("id"), str)
            and meta.get("id") == session_id
            and meta.get("logMtimeNs") == stat_result.st_mtime_ns
            and meta.get("logSize") == stat_result.st_size
            and isinstance(meta.get("createdAt"), int)
            and isinstance(meta.get("turnCount"), int)
            and isinstance(meta.get("eventCount"), int)
        ):
            return SessionSummary(
                id=meta["id"],
                title=meta.get("title") if isinstance(meta.get("title"), str) else None,
                createdAt=meta["createdAt"],
                updatedAt=int(meta.get("updatedAt") or meta["createdAt"]),
                cwd=meta.get("cwd") if isinstance(meta.get("cwd"), str) else None,
                turnCount=meta["turnCount"],
                eventCount=meta["eventCount"],
                model=meta.get("model") if isinstance(meta.get("model"), str) else None,
                origin=meta.get("origin") if isinstance(meta.get("origin"), str) else None,
                parentSession=(
                    meta.get("parentSession") if isinstance(meta.get("parentSession"), str) else None
                ),
            )

        # Cache miss or stale: scan log once and refresh meta.json.
        header, model, events = self._load_from_disk(session_id)
        turn_count = sum(1 for event in events if getattr(event, "type", None) == "turn/start")
        updated_at = (
            int(stat_result.st_mtime * 1000) if stat_result is not None and events else header.createdAt
        )
        title = header.title
        if not title:
            title = self._derive_title(events)
            if title:
                header = replace(header, title=title, titleSource="fallback")
        temp_session = Session(header)
        self._write_meta(
            temp_session,
            model=model or "deepseek-chat",
            turn_count=turn_count,
            event_count=len(events),
            updated_at=updated_at,
        )
        return SessionSummary(
            id=header.id,
            title=title,
            createdAt=header.createdAt,
            updatedAt=updated_at,
            cwd=header.cwd,
            turnCount=turn_count,
            eventCount=len(events),
            model=model,
            origin=header.origin,
            parentSession=header.parentSession,
        )

    def _derive_title(self, events: list[Any]) -> str | None:
        for event in events:
            if getattr(event, "type", None) != "user/message":
                continue
            data = event.data
            if getattr(getattr(data, "source", None), "kind", None) != "user":
                continue
            text = extract_text_content(data.content)
            title = smart_title(text, TITLE_FALLBACK_MAX_BYTES)
            if title:
                return title
        return None

    # -- writers ----------------------------------------------------------

    def _attach(self, session: Session) -> None:
        self._detach(session.id)
        existing = self._existing_log_path(session.id)
        is_zstd = existing is not None and existing.name.endswith(".zstd")
        path = existing if is_zstd else self._log_path(session.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        if is_zstd:
            try:
                import zstandard  # type: ignore[import-not-found]
            except ImportError as error:
                raise SessionFormatError(
                    f'cannot append compressed log "{path.name}": install the "zstandard" package'
                ) from error
            cctx = zstandard.ZstdCompressor()
            needs_newline = False
            try:
                prior_text = _read_text_log(path)
                needs_newline = bool(prior_text) and not prior_text.endswith("\n")
            except (OSError, SessionFormatError):
                needs_newline = False
            handle: Any = path.open("ab")
            state = {"prefix": "\n" if needs_newline else ""}

            def write(event: Any) -> None:
                line = json.dumps(dumps_event(event), ensure_ascii=False, separators=(",", ":"))
                payload = (state["prefix"] + line + "\n").encode("utf-8")
                state["prefix"] = ""
                handle.write(cctx.compress(payload))
                handle.flush()
                self._after_event_written(session, event)
        else:
            needs_newline = False
            if path.is_file() and path.stat().st_size > 0:
                with path.open("rb") as probe:
                    probe.seek(-1, 2)
                    needs_newline = probe.read(1) != b"\n"
            handle = path.open("a", encoding="utf-8", newline="\n")
            state = {"prefix": "\n" if needs_newline else ""}

            def write(event: Any) -> None:
                line = json.dumps(dumps_event(event), ensure_ascii=False, separators=(",", ":"))
                handle.write(state["prefix"] + line + "\n")
                state["prefix"] = ""
                handle.flush()
                self._after_event_written(session, event)

        unsubscribe = session.subscribe(write)
        self._writers[session.id] = (handle, unsubscribe)

    def _after_event_written(self, session: Session, event: Any) -> None:
        event_type = getattr(event, "type", None)
        if event_type == "turn/start":
            self._turn_counts[session.id] = self._turn_counts.get(session.id, 0) + 1
        elif event_type == "request/context":
            model = getattr(getattr(event, "data", None), "model", None)
            if isinstance(model, str) and model:
                self._models[session.id] = model
        self._maybe_title(session, event)
        if event_type in ("turn/start", "turn/end", "user/message", "request/context"):
            self._write_meta(
                session,
                model=self._models.get(session.id, "deepseek-chat"),
                turn_count=self._turn_counts.get(session.id, 0),
                event_count=len(session.events),
            )

    def _maybe_title(self, session: Session, event: Any) -> None:
        if session.header.title:
            return
        if getattr(event, "type", None) != "user/message":
            return
        data = event.data
        if getattr(getattr(data, "source", None), "kind", None) != "user":
            return
        text = extract_text_content(data.content)
        title = smart_title(text, TITLE_FALLBACK_MAX_BYTES)
        if not title:
            return
        session.header = replace(session.header, title=title, titleSource="fallback")
        self._write_meta(
            session,
            model=self._models.get(session.id, "deepseek-chat"),
            turn_count=self._turn_counts.get(session.id, 0),
            event_count=len(session.events),
        )

    def set_title(self, session_id: str, title: str, *, source: str = "user") -> SessionHeader:
        """Rename one session.

        :param session_id: session identity.
        :param title: replacement title; normalized to one terminal-safe line.
        :param source: who produced the title — ``"user"``, ``"fallback"``, or ``"llm"``.
        :returns: the stored header.
        :raises SessionNotFoundError: when the session does not exist.
        :raises ValueError: when the title is empty or ``source`` is unknown.
        """
        if source not in _TITLE_SOURCES:
            raise ValueError(f'unknown title source "{source}"; expected one of {sorted(_TITLE_SOURCES)}')
        session = self.get(session_id)
        normalized = normalize_session_title(title, TITLE_MAX_BYTES)
        if not normalized:
            raise ValueError("title must not be empty")
        session.header = replace(session.header, title=normalized, titleSource=source)
        self._write_meta(
            session,
            model=self._models.get(session_id, "deepseek-chat"),
            turn_count=self._turn_counts.get(session_id, 0),
            event_count=len(session.events),
        )
        return session.header

    def _detach(self, session_id: str) -> None:
        entry = self._writers.pop(session_id, None)
        if entry is None:
            return
        handle, unsubscribe = entry
        try:
            unsubscribe()
        finally:
            handle.close()
