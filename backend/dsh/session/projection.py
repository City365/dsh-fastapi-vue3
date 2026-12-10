"""Session projection registry and core built-in projections.

1:1 Python counterpart of ``@deepseek-ai/dsh-session-projection`` +
``@deepseek-ai/dsh-session-stats`` + ``@deepseek-ai/dsh-session-turn-outline`` +
``conversationContinuation``:

- Every projection unit is a pure synchronous fold ``(state, event) -> state``
  with an optional client wire ``view(state)``.
- The registry maintains per-session watermark caches ``(last_seq, state)`` so
  incremental appends fold in O(1) instead of rescanning the full log.
- Built-in projections supply ``sessionStats``, ``turnOutline``, ``turnBoundary``,
  ``modelSelection``, and ``conversationContinuation``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any, Generic, TypeVar

from dsh.contracts.messages import extract_text_content
from dsh.core.session import Session, SessionHeader

S = TypeVar("S")
V = TypeVar("V")

__all__ = [
    "ProjectionCache",
    "ProjectionDefinition",
    "ProjectionHandle",
    "SessionProjectionRegistry",
    "build_default_projections",
    "conversation_continuation_projection",
    "model_selection_projection",
    "session_stats_projection",
    "turn_boundary_projection",
    "turn_outline_projection",
]


@dataclass(frozen=True)
class ProjectionDefinition(Generic[S, V]):
    """One pure synchronous fold unit registered in :class:`SessionProjectionRegistry`."""

    key: str
    init: Callable[[SessionHeader], S]
    apply: Callable[[S, Any], S]
    view: Callable[[S], V] | None = None
    include_in_summary: bool = True


@dataclass
class _Cell:
    last_seq: int
    state: Any
    last_view: Any = None


class ProjectionHandle(Generic[S]):
    """Registration handle allowing reads even after unregistering."""

    def __init__(
        self,
        registry: "SessionProjectionRegistry",
        definition: ProjectionDefinition[S, Any],
    ) -> None:
        self._registry = registry
        self._definition = definition
        self._disposed = False

    @property
    def key(self) -> str:
        return self._definition.key

    def state_of(self, session: Session) -> S:
        return self._registry._fold_unit(self._definition, session)

    def reader_for(self, session: Session) -> Callable[[], S]:
        return lambda: self.state_of(session)

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._registry._unregister(self._definition)


class SessionProjectionRegistry:
    """Drives registered projection units over committed session events with watermark caching."""

    def __init__(self, cache: "ProjectionCache | None" = None) -> None:
        self._units: dict[str, ProjectionDefinition[Any, Any]] = {}
        self._cells: dict[tuple[str, str], _Cell] = {}
        self._subscribers: dict[str, list[Callable[[str, dict[str, Any]], None]]] = {}
        self._attached_sessions: dict[str, Callable[[], None]] = {}
        self._cache = cache

    def register(self, definition: ProjectionDefinition[S, Any]) -> ProjectionHandle[S]:
        if definition.key in self._units:
            raise ValueError(f'projection "{definition.key}" is already registered')
        self._units[definition.key] = definition
        return ProjectionHandle(self, definition)

    def _unregister(self, definition: ProjectionDefinition[Any, Any]) -> None:
        if self._units.get(definition.key) is definition:
            del self._units[definition.key]

    def attach(self, session: Session) -> Callable[[], None]:
        """Subscribe to live appends on ``session`` to push projection deltas immediately."""
        if session.id in self._attached_sessions:
            return self._attached_sessions[session.id]

        def on_event(event: Any) -> None:
            changed: dict[str, Any] = {}
            for key, unit in list(self._units.items()):
                cell = self._cells.get((session.id, key))
                if cell is None:
                    state = self._fold_unit(unit, session)
                    if unit.view is not None:
                        view_val = unit.view(state)
                        self._cells[(session.id, key)].last_view = view_val
                        changed[key] = view_val
                    continue
                if event.seq <= cell.last_seq:
                    continue
                next_state = unit.apply(cell.state, event)
                cell.last_seq = event.seq
                if next_state is not cell.state:
                    cell.state = next_state
                    if unit.view is not None:
                        view_val = unit.view(next_state)
                        if view_val != cell.last_view:
                            cell.last_view = view_val
                            changed[key] = view_val
            if changed:
                self._notify(session.id, changed)
                if self._cache is not None and getattr(event, "type", None) in ("turn/end", "compaction/end"):
                    self._cache.save(session.id, session.last_seq, self.snapshot(session))

        unsub = session.subscribe(on_event)

        def detach() -> None:
            unsub()
            self._attached_sessions.pop(session.id, None)

        self._attached_sessions[session.id] = detach
        return detach

    def subscribe(self, session_id: str, listener: Callable[[str, dict[str, Any]], None]) -> Callable[[], None]:
        bucket = self._subscribers.setdefault(session_id, [])
        bucket.append(listener)

        def unsub() -> None:
            if listener in bucket:
                bucket.remove(listener)

        return unsub

    def _notify(self, session_id: str, changed: dict[str, Any]) -> None:
        for listener in tuple(self._subscribers.get(session_id, ())):
            listener(session_id, changed)

    def _fold_unit(self, unit: ProjectionDefinition[S, Any], session: Session) -> S:
        cache_key = (session.id, unit.key)
        cell = self._cells.get(cache_key)
        events = session.events
        if cell is None or (events and cell.last_seq > events[-1].seq):
            state = unit.init(session.header)
            last_seq = -1
            for event in events:
                state = unit.apply(state, event)
                last_seq = event.seq
            cell = _Cell(last_seq=last_seq, state=state)
            self._cells[cache_key] = cell
            return state
        if events and events[-1].seq > cell.last_seq:
            state = cell.state
            for event in events:
                if event.seq > cell.last_seq:
                    state = unit.apply(state, event)
                    cell.last_seq = event.seq
            cell.state = state
        return cell.state

    def snapshot(self, session: Session, *, keys: list[str] | None = None) -> dict[str, Any]:
        """Compute client wire views for all (or selected) registered projections."""
        target_keys = keys if keys is not None else list(self._units.keys())
        views: dict[str, Any] = {}
        for key in target_keys:
            unit = self._units.get(key)
            if unit is None or unit.view is None:
                continue
            state = self._fold_unit(unit, session)
            view_val = unit.view(state)
            self._cells[(session.id, key)].last_view = view_val
            views[key] = view_val
        return views


class ProjectionCache:
    """Persisted checkpoint cache under ``<home>/storages/session_projcache/<id>.json``."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def _path(self, session_id: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in ("_", "-", ".") else "_" for ch in session_id)
        return self._root / f"{safe}.json"

    def load(self, session_id: str, expected_last_seq: int) -> dict[str, Any] | None:
        path = self._path(session_id)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(raw, dict) and raw.get("lastSeq") == expected_last_seq and isinstance(raw.get("views"), dict):
            return raw["views"]
        return None

    def save(self, session_id: str, last_seq: int, views: dict[str, Any]) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        path = self._path(session_id)
        payload = {"lastSeq": last_seq, "views": views}
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# Built-in projections (1:1 with DSH core projections)
# ---------------------------------------------------------------------------


def _event_type(event: Any) -> str:
    return str(getattr(event, "type", ""))


def _data(event: Any) -> Any:
    return getattr(event, "data", None)


def session_stats_projection() -> ProjectionDefinition[dict[str, Any], dict[str, Any]]:
    """Whole-log turn/step/token totals (`dsh-session-stats`)."""

    def init(_header: SessionHeader) -> dict[str, Any]:
        return {
            "turns": 0,
            "steps": 0,
            "inputTokens": 0,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "outputTokens": 0,
            "totalTokens": 0,
            "compactions": 0,
        }

    def apply(state: dict[str, Any], event: Any) -> dict[str, Any]:
        kind = _event_type(event)
        if kind == "turn/start":
            return {**state, "turns": state["turns"] + 1}
        if kind == "step/start":
            return {**state, "steps": state["steps"] + 1}
        if kind == "compaction/summary":
            return {**state, "compactions": state["compactions"] + 1}
        if kind == "assistant/message":
            usage = getattr(_data(event), "usage", None)
            if usage is None:
                return state
            inp = int(getattr(usage, "inputTokens", 0) or 0)
            cr = int(getattr(usage, "cacheReadTokens", 0) or 0)
            cw = int(getattr(usage, "cacheWriteTokens", 0) or 0)
            out = int(getattr(usage, "outputTokens", 0) or 0)
            tot = inp + cr + cw + out
            return {
                **state,
                "inputTokens": state["inputTokens"] + inp,
                "cacheReadTokens": state["cacheReadTokens"] + cr,
                "cacheWriteTokens": state["cacheWriteTokens"] + cw,
                "outputTokens": state["outputTokens"] + out,
                "totalTokens": state["totalTokens"] + tot,
            }
        return state

    return ProjectionDefinition(key="sessionStats", init=init, apply=apply, view=lambda s: dict(s))


def turn_outline_projection() -> ProjectionDefinition[list[dict[str, Any]], list[dict[str, Any]]]:
    """Whole-log navigable turn outline (`dsh-session-turn-outline`)."""

    def init(_header: SessionHeader) -> list[dict[str, Any]]:
        return []

    def apply(state: list[dict[str, Any]], event: Any) -> list[dict[str, Any]]:
        kind = _event_type(event)
        data = _data(event)
        if kind == "turn/start":
            turn = int(getattr(data, "turn", len(state) + 1))
            return [
                *state,
                {
                    "turn": turn,
                    "startSeq": event.seq,
                    "endSeq": None,
                    "startTime": event.time,
                    "endTime": None,
                    "endReason": None,
                    "promptPreview": "",
                    "replyPreview": "",
                },
            ]
        if not state:
            return state
        last = state[-1]
        if kind == "user/message" and not last["promptPreview"]:
            source_kind = getattr(getattr(data, "source", None), "kind", None)
            if source_kind == "user":
                text = extract_text_content(getattr(data, "content", []) or [], separator=" ", trim=True)
                if text:
                    updated = {**last, "promptPreview": text[:80]}
                    return [*state[:-1], updated]
        if kind == "assistant/message":
            msg = getattr(data, "message", None)
            text = extract_text_content(getattr(msg, "content", []) or [], separator=" ", trim=True)
            if text:
                updated = {**last, "replyPreview": text[:160]}
                return [*state[:-1], updated]
        if kind == "turn/end":
            reason = getattr(data, "reason", None)
            reason_kind = getattr(reason, "kind", None) if reason is not None else None
            updated = {
                **last,
                "endSeq": event.seq,
                "endTime": event.time,
                "endReason": reason_kind,
            }
            return [*state[:-1], updated]
        return state

    return ProjectionDefinition(
        key="turnOutline",
        init=init,
        apply=apply,
        view=lambda s: [dict(item) for item in s],
        include_in_summary=False,
    )


def turn_boundary_projection() -> ProjectionDefinition[dict[str, Any], dict[str, Any]]:
    """Current open/closed turn and step coordinates (`turnBoundaryOf`)."""

    def init(_header: SessionHeader) -> dict[str, Any]:
        return {"turn": 0, "step": 0, "turnOpen": False, "stepOpen": False}

    def apply(state: dict[str, Any], event: Any) -> dict[str, Any]:
        kind = _event_type(event)
        data = _data(event)
        if kind == "turn/start":
            return {"turn": int(getattr(data, "turn", 0)), "step": 0, "turnOpen": True, "stepOpen": False}
        if kind == "step/start":
            return {**state, "step": int(getattr(data, "step", 0)), "stepOpen": True}
        if kind == "step/end":
            return {**state, "stepOpen": False}
        if kind == "turn/end":
            return {**state, "turnOpen": False, "stepOpen": False}
        return state

    return ProjectionDefinition(key="turnBoundary", init=init, apply=apply, view=lambda s: dict(s))


def model_selection_projection() -> ProjectionDefinition[dict[str, Any], dict[str, Any]]:
    """Latest committed model route (`modelSelection`)."""

    def init(_header: SessionHeader) -> dict[str, Any]:
        return {"provider": None, "model": None, "contextWindow": None}

    def apply(state: dict[str, Any], event: Any) -> dict[str, Any]:
        kind = _event_type(event)
        data = _data(event)
        if kind == "request/context":
            return {
                "provider": getattr(data, "provider", state["provider"]),
                "model": getattr(data, "model", state["model"]),
                "contextWindow": getattr(data, "contextWindow", state["contextWindow"]),
            }
        return state

    return ProjectionDefinition(key="modelSelection", init=init, apply=apply, view=lambda s: dict(s))


_CONTINUABLE_ERROR_CODES = frozenset(
    {"RATE_LIMIT", "SERVER", "PROVIDER_ERROR", "TIMEOUT", "TRANSPORT", "EMPTY_RESPONSE", "STREAM_CLOSED", "INVALID_TOOL_ARGUMENTS"}
)


def conversation_continuation_projection() -> ProjectionDefinition[dict[str, Any], dict[str, Any]]:
    """Eligibility for the 'Continue generating' retry action (`conversationContinuation`)."""

    def init(_header: SessionHeader) -> dict[str, Any]:
        return {"eligible": False, "failureSeq": None, "hasHumanInput": False, "hasFailedAttempt": False}

    def apply(state: dict[str, Any], event: Any) -> dict[str, Any]:
        kind = _event_type(event)
        data = _data(event)
        if kind == "turn/start":
            return {**state, "eligible": False, "failureSeq": None, "hasFailedAttempt": False}
        if kind == "user/message":
            source_kind = getattr(getattr(data, "source", None), "kind", None)
            if source_kind == "user":
                return {**state, "hasHumanInput": True}
            return state
        if kind == "assistant/attempt":
            return {**state, "hasFailedAttempt": True}
        if kind == "turn/end":
            reason = getattr(data, "reason", None)
            reason_kind = getattr(reason, "kind", None)
            if reason_kind == "error" and state["hasHumanInput"] and state["hasFailedAttempt"]:
                err = getattr(reason, "error", None)
                code = getattr(err, "code", "")
                if code in _CONTINUABLE_ERROR_CODES:
                    return {**state, "eligible": True, "failureSeq": event.seq}
            return {**state, "eligible": False, "failureSeq": None}
        return state

    return ProjectionDefinition(
        key="conversationContinuation",
        init=init,
        apply=apply,
        view=lambda s: {"eligible": s["eligible"], "failureSeq": s["failureSeq"]},
        include_in_summary=False,
    )


def build_default_projections(cache: ProjectionCache | None = None) -> SessionProjectionRegistry:
    """Create a registry pre-populated with all core DSH projections."""
    registry = SessionProjectionRegistry(cache=cache)
    registry.register(session_stats_projection())
    registry.register(turn_outline_projection())
    registry.register(turn_boundary_projection())
    registry.register(model_selection_projection())
    registry.register(conversation_continuation_projection())
    return registry
