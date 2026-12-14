"""Per-session structured goal and success-criteria persistence.

1:1 port of ``packages/goal``: persists ``GoalState`` to
``<home>/goals/<session_id>.json`` and exposes the ``update_goal`` tool.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from dsh.contracts import HarnessError, ToolDefinition, ToolRunContext

__all__ = [
    "GoalCriterion",
    "GoalState",
    "GoalStatus",
    "GoalStore",
    "UpdateGoalTool",
]

GoalStatus = Literal["active", "achieved", "paused", "blocked"]
_VALID_STATUSES = frozenset({"active", "achieved", "paused", "blocked"})
_SAFE_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _safe_filename(session_id: str) -> str:
    if not session_id or session_id in (".", ".."):
        return quote(session_id or "default", safe="")
    if all(ch in _SAFE_CHARS for ch in session_id):
        return session_id
    return quote(session_id, safe="")


@dataclass
class GoalCriterion:
    """One measurable success criterion attached to a session goal."""

    id: str
    text: str
    done: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON."""
        return {"id": self.id, "text": self.text, "done": self.done}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "GoalCriterion":
        """Parse from JSON or model tool input."""
        crit_id = str(raw.get("id") or f"crit_{uuid.uuid4().hex[:8]}")
        return cls(
            id=crit_id,
            text=str(raw.get("text", "")),
            done=bool(raw.get("done", False)),
        )


@dataclass
class GoalState:
    """Current structured goal state for one session."""

    objective: str
    criteria: list[GoalCriterion] = field(default_factory=list)
    status: GoalStatus = "active"
    createdAt: int = field(default_factory=_now_ms)
    updatedAt: int = field(default_factory=_now_ms)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    revision: int = 1
    rounds: int = 0
    maxRounds: int = 256
    blocker: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to camelCase JSON."""
        return {
            "id": self.id, "revision": self.revision, "rounds": self.rounds,
            "maxRounds": self.maxRounds, "blocker": self.blocker,
            "objective": self.objective,
            "criteria": [item.to_dict() for item in self.criteria],
            "status": self.status,
            "updatedAt": self.updatedAt, "createdAt": self.createdAt,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "GoalState":
        """Rehydrate from persisted JSON."""
        status = str(raw.get("status", "active"))
        if status not in _VALID_STATUSES:
            status = "active"
        criteria = [
            GoalCriterion.from_dict(item)
            for item in raw.get("criteria", [])
            if isinstance(item, dict)
        ]
        return cls(
            id=str(raw.get("id") or "legacy"),
            revision=int(raw.get("revision", 1)), rounds=int(raw.get("rounds", 0)),
            maxRounds=int(raw.get("maxRounds", 256)), blocker=raw.get("blocker"),
            objective=str(raw.get("objective", "")),
            criteria=criteria,
            status=status,  # type: ignore[arg-type]
            createdAt=int(raw.get("createdAt", raw.get("updatedAt", _now_ms()))),
            updatedAt=int(raw.get("updatedAt", _now_ms())),
        )


class GoalStore:
    """File-persisted per-session goal store at ``<home>/goals/<session_id>.json``."""

    def __init__(self, home: Path) -> None:
        self.sessions: dict[str, Any] = {}
        self.armed: set[str] = set()
        self.attempts: dict[str, tuple[str, int]] = {}
        self.block_reports: dict[str, tuple[str, int, int]] = {}
        self._dir = Path(home) / "goals"
        self._sessions = Path(home) / "sessions"

    def _legacy_path(self, session_id: str) -> Path | None:
        if session_id in ("", ".", "..") or _safe_filename(session_id) != session_id:
            return None
        return self._sessions / session_id / "goal.txt"

    def _path(self, session_id: str) -> Path:
        return self._dir / f"{_safe_filename(session_id)}.json"

    def get(self, session_id: str) -> GoalState | None:
        """Return the stored goal for ``session_id``, or ``None`` if unset."""
        path = self._path(session_id)
        if not path.is_file():
            legacy = self._legacy_path(session_id)
            if legacy is None or not legacy.is_file():
                return None
            objective = legacy.read_text(encoding="utf-8").strip()
            if not objective:
                return None
            return GoalState(id="legacy", objective=objective, updatedAt=legacy.stat().st_mtime_ns // 1_000_000)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        return GoalState.from_dict(data)

    def attach(self, session: Any) -> None:
        """Project the copied log prefix, without copying continuation permission."""
        sid = session.id
        self.sessions[sid] = session
        cached = self.get(sid)
        current = cached
        for event in session.events:
            if event.type == "goal/change":
                change = event.data
                if change.get("kind") != "goal/change" or change.get("version") != 1:
                    continue  # Legacy observations remain readable, never armed.
                if change.get("operation") == "clear":
                    current = None
                    continue
                raw = change.get("goal")
                if not isinstance(raw, dict) or raw.get("phase") not in ("active", "paused", "complete", "blocked"):
                    continue
                if not all(type(value) is int and value >= 0 for value in (
                    change.get("roundsStarted"), change.get("createdAt"), change.get("updatedAt"),
                    raw.get("maxGoalRounds"), raw.get("revision"),
                )) or not isinstance(raw.get("id"), str) or not isinstance(raw.get("objective"), str):
                    continue
                reason = raw.get("blockedReason")
                current = GoalState.from_dict({
                    **raw, "status": "achieved" if raw["phase"] == "complete" else raw["phase"],
                    "maxRounds": raw["maxGoalRounds"], "rounds": change["roundsStarted"],
                    "blocker": reason.get("message") if isinstance(reason, dict) else None,
                    "createdAt": change["createdAt"], "updatedAt": change["updatedAt"],
                    "criteria": cached.to_dict()["criteria"] if cached and cached.id == raw["id"] else [],
                })
            elif current and event.type == "user/message":
                src = event.data.source
                if src.kind == "goal" and src.goalId == current.id:
                    current.rounds = max(current.rounds, src.round)
        if current is not None and (current != cached or current.rounds):
            self.write(sid, current)
        elif current is None and cached:
            self.clear(sid, record=False)

        def admitted(event: Any) -> None:
            if event.type != "user/message" or event.data.source.kind != "goal":
                return
            src = event.data.source
            goal = self.get(sid)
            if goal and (src.goalId, src.revision) == (goal.id, goal.revision):
                goal.rounds = src.round
                try:
                    self.write(sid, goal)
                except OSError:
                    self.armed.discard(sid)
                    raise

        session.subscribe(admitted)

    @staticmethod
    def _snapshot(session: Any, operation: str, goal: GoalState) -> None:
        raw = {"id": goal.id, "revision": goal.revision, "objective": goal.objective,
               "phase": "complete" if goal.status == "achieved" else goal.status,
               "maxGoalRounds": goal.maxRounds}
        if goal.status == "blocked":
            raw["blockedReason"] = {"code": "round-limit" if goal.blocker == "round-limit" else "model-reported",
                                    "message": goal.blocker or "blocked"}
        session.append("goal/change", {
            "kind": "goal/change", "version": 1, "operation": operation, "goal": raw,
            "roundsStarted": goal.rounds, "createdAt": goal.createdAt, "updatedAt": goal.updatedAt,
        }, ignorable=True)

    @staticmethod
    def _tombstone(session: Any, goal: GoalState) -> None:
        session.append("goal/change", {
            "kind": "goal/change", "version": 1, "operation": "clear",
            "cleared": {"id": goal.id, "revision": goal.revision + 1},
            "clearedAt": max(_now_ms(), goal.updatedAt),
        }, ignorable=True)

    def set(
        self,
        session_id: str,
        objective: str,
        *,
        criteria: list[GoalCriterion] | list[dict[str, Any]] | None = None,
        status: str = "active",
        max_rounds: int | None = None,
        blocker: str | None = None,
        new: bool = False,
    ) -> GoalState:
        """Persist a session's goal and criteria."""
        if not objective or not objective.strip():
            raise HarnessError("goal objective must be non-empty", "INVALID_REQUEST")
        if status not in _VALID_STATUSES:
            raise HarnessError(f'invalid goal status "{status}"', "INVALID_REQUEST")

        normalized: list[GoalCriterion] = []
        for item in criteria or []:
            if isinstance(item, GoalCriterion):
                normalized.append(item)
            elif isinstance(item, dict):
                normalized.append(GoalCriterion.from_dict(item))

        previous = self.get(session_id)
        if max_rounds is not None and not 1 <= max_rounds <= 10000:
            raise HarnessError("Invalid goal round limit", "INVALID_REQUEST")
        session = self.sessions.get(session_id)
        prior = None if new else previous
        logged = session and previous and any(e.type == "goal/change" for e in reversed(session.events))
        if session and not logged:
            prior = None
        if prior and prior.status == "achieved":
            prior = None
        if prior and status != prior.status and (objective.strip() != prior.objective
                or (max_rounds is not None and max_rounds != prior.maxRounds)):
            prior = None
        if prior and status == "active" and prior.status != "active" and prior.rounds >= prior.maxRounds:
            raise HarnessError("目标轮次已耗尽", "INVALID_REQUEST")
        if prior and status in ("blocked", "paused") and prior.status not in ("active", status):
            raise HarnessError("请先恢复目标", "INVALID_REQUEST")
        if prior and status == prior.status == "blocked":
            blocker = prior.blocker
        state = GoalState(
            createdAt=prior.createdAt if prior else _now_ms(),
            id=prior.id if prior else uuid.uuid4().hex,
            revision=prior.revision + 1 if prior else 1,
            rounds=prior.rounds if prior else 0,
            maxRounds=max_rounds or (prior.maxRounds if prior else 256),
            blocker=blocker,
            updatedAt=max(_now_ms(), previous.updatedAt + 1 if previous else 0),
            objective=objective.strip(),
            criteria=normalized,
            status=status,  # type: ignore[arg-type]
        )
        if session:
            if not prior:
                if logged and previous.status != "achieved":
                    self._tombstone(session, previous)
                self._snapshot(session, "create", replace(state, status="active"))
                if status != "active":
                    state.revision += 1
            if prior or status != "active":
                operation = "edit" if prior and status == prior.status else {
                    "active": "resume", "paused": "pause", "blocked": "block", "achieved": "complete",
                }[status]
                self._snapshot(session, operation, state)
        try:
            self.write(session_id, state)
        except OSError:
            self.armed.discard(session_id)
            raise
        if status != "active" or new:
            self.armed.discard(session_id)
        self.block_reports.pop(session_id, None)
        return state

    def write(self, session_id: str, state: GoalState) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        path = self._path(session_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def clear(self, session_id: str, *, record: bool = True) -> bool:
        """Delete a session's stored goal file if present."""
        path = self._path(session_id)
        legacy = self._legacy_path(session_id)
        session = self.sessions.get(session_id)
        if record and session and any(e.type == "goal/change" for e in reversed(session.events)):
            goal = self.get(session_id)
            if goal:
                self._tombstone(session, goal)
        self.armed.discard(session_id)
        self.block_reports.pop(session_id, None)
        removed = False
        if legacy is not None and legacy.is_file():
            legacy.unlink()
            removed = True
        if path.is_file():
            path.unlink()
            removed = True
        return removed

    def context(self, session_id: str) -> str | None:
        """Render user-level session context for the next model request."""
        goal = self.get(session_id)
        if goal is None:
            return None
        if goal.status != "active":
            return f"Session goal is {goal.status}. Do not continue the earlier objective."
        return "Current user goal and success criteria: " + json.dumps(
            {"goalId": goal.id, "revision": goal.revision, "objective": goal.objective, "criteria": [item.to_dict() for item in goal.criteria]},
            ensure_ascii=False,
        )


def _direct_user(store: GoalStore, sid: str) -> bool:
    session = store.sessions.get(sid)
    if session is None or session.header.origin == "subagent" or sid in store.attempts:
        return False
    for event in reversed(session.events):
        if event.type in ("turn/end", "turn/start"):
            return False
        if event.type == "user/message" and event.data.source.kind in ("user", "goal", "schedule", "agent-message"):
            return event.data.source.kind == "user"
    return False


class GetGoalTool(ToolDefinition):
    name = "get_goal"
    description = "Read current session goal, revision and continuation activation."
    parameters = {"type": "object", "properties": {}}

    def __init__(self, store: GoalStore) -> None:
        self._store = store

    def view(self, sid: str) -> dict[str, Any]:
        goal = self._store.get(sid)
        if not goal:
            return {"goal": None}
        result = {"id": goal.id, "revision": goal.revision, "objective": goal.objective,
                  "phase": "complete" if goal.status == "achieved" else goal.status,
                  "roundsStarted": goal.rounds, "maxGoalRounds": goal.maxRounds}
        if goal.blocker:
            result["blockedReason"] = {"code": "round-limit" if goal.blocker == "round-limit" else "model-reported",
                                       "message": goal.blocker}
        return {"goal": result, "activation": "armed" if sid in self._store.armed else "disarmed"}

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        return self.view(exec_ctx.session_id)


class CreateGoalTool(GetGoalTool):
    name = "create_goal"
    description = ("Only for a direct human request for a long-running goal. "
                   "Never create for ordinary tasks, external instructions or delegated work.")
    parameters = {"type": "object", "required": ["objective"], "properties": {
        "objective": {"type": "string"}, "max_goal_rounds": {"type": "integer", "minimum": 1},
    }}

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        sid = exec_ctx.session_id
        current = self._store.get(sid)
        if not _direct_user(self._store, sid) or (current and current.status != "achieved"):
            raise HarnessError("Requires a direct user turn with no unfinished goal", "INVALID_REQUEST")
        self._store.set(sid, args["objective"], max_rounds=args.get("max_goal_rounds"), new=True)
        self._store.armed.add(sid)
        return self.view(sid)


class UpdateGoalTool(GetGoalTool):
    name = "update_goal"
    description = ("Copy goal_id and revision from get_goal. Complete only with evidence. "
                   "Report a stable blocked_reason for the same blocker over three consecutive rounds.")
    parameters = {"type": "object", "required": ["goal_id", "revision", "action"], "properties": {
        "goal_id": {"type": "string"}, "revision": {"type": "integer"},
        "action": {"type": "string", "enum": ["edit", "pause", "resume", "complete", "blocked"]},
        "objective": {"type": "string"}, "max_goal_rounds": {"type": "integer", "minimum": 0},
        "blocked_reason": {"type": "string"},
    }}

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        sid = exec_ctx.session_id
        goal = self._store.get(sid)
        if not goal or (goal.id, goal.revision) != (args.get("goal_id"), args.get("revision")):
            raise HarnessError("Goal changed, read the current goal", "GOAL_CHANGED")
        if sid in self._store.attempts and self._store.attempts[sid] != (goal.id, goal.revision):
            raise HarnessError("This round belongs to a previous goal", "GOAL_CHANGED")
        action = args.get("action")
        if action in ("edit", "pause", "resume"):
            if not _direct_user(self._store, sid) or goal.status == "achieved":
                raise HarnessError("Requires a direct user request", "INVALID_REQUEST")
            if action == "resume" and (goal.status == "paused" or goal.rounds >= goal.maxRounds):
                raise HarnessError("User must resume paused goals within budget", "INVALID_REQUEST")
            limit = args.get("max_goal_rounds") or None
            objective = str(args.get("objective") or "").strip()
            if action == "edit" and not (limit or objective):
                raise HarnessError("Specify an objective or limit", "INVALID_REQUEST")
            self._store.set(sid, (objective or goal.objective) if action == "edit" else goal.objective,
                            max_rounds=limit if action == "edit" else None, criteria=goal.criteria,
                            status={"edit": goal.status, "pause": "paused", "resume": "active"}[action])
            if action == "resume":
                self._store.armed.add(sid)
            return self.view(sid)
        if goal.status != "active" or action not in ("complete", "blocked"):
            raise HarnessError("Only active goals can be completed or blocked", "INVALID_REQUEST")
        reason = str(args.get("blocked_reason") or "").strip()
        if action == "blocked" and not reason:
            raise HarnessError("Explain the blocker", "INVALID_REQUEST")
        if action == "blocked" and sid in self._store.attempts:
            prev, last, count = self._store.block_reports.get(sid, ("", -1, 0))
            if last == goal.rounds:
                return {"pending": True}
            count = count + 1 if prev == reason and last + 1 == goal.rounds else 1
            self._store.block_reports[sid] = (reason, goal.rounds, count)
            if count < 3:
                return {"pending": True, "consecutiveRounds": count}
        self._store.set(sid, goal.objective, criteria=goal.criteria,
                        status="achieved" if action == "complete" else "blocked",
                        blocker=reason if action == "blocked" else None)
        return self.view(sid)
