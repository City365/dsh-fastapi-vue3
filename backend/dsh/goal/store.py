"""Per-session structured goal and success-criteria persistence.

1:1 port of ``packages/goal``: persists ``GoalState`` to
``<home>/goals/<session_id>.json`` and exposes the ``update_goal`` tool.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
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

GoalStatus = Literal["active", "achieved", "paused"]
_VALID_STATUSES = frozenset({"active", "achieved", "paused"})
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
    updatedAt: int = field(default_factory=_now_ms)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to camelCase JSON."""
        return {
            "objective": self.objective,
            "criteria": [item.to_dict() for item in self.criteria],
            "status": self.status,
            "updatedAt": self.updatedAt,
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
            objective=str(raw.get("objective", "")),
            criteria=criteria,
            status=status,  # type: ignore[arg-type]
            updatedAt=int(raw.get("updatedAt", _now_ms())),
        )


class GoalStore:
    """File-persisted per-session goal store at ``<home>/goals/<session_id>.json``."""

    def __init__(self, home: Path) -> None:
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
            return GoalState(objective=objective, updatedAt=legacy.stat().st_mtime_ns // 1_000_000)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        return GoalState.from_dict(data)

    def set(
        self,
        session_id: str,
        objective: str,
        *,
        criteria: list[GoalCriterion] | list[dict[str, Any]] | None = None,
        status: str = "active",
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
        state = GoalState(
            updatedAt=max(_now_ms(), previous.updatedAt + 1 if previous else 0),
            objective=objective.strip(),
            criteria=normalized,
            status=status,  # type: ignore[arg-type]
        )
        self._dir.mkdir(parents=True, exist_ok=True)
        path = self._path(session_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return state

    def clear(self, session_id: str) -> bool:
        """Delete a session's stored goal file if present."""
        path = self._path(session_id)
        legacy = self._legacy_path(session_id)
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
            {"objective": goal.objective, "criteria": [item.to_dict() for item in goal.criteria]},
            ensure_ascii=False,
        )


class UpdateGoalTool(ToolDefinition):
    """Create or update the structured goal and criteria for the current session."""

    name = "update_goal"
    description = "Set or update the session's structured objective, success criteria, and status."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "objective": {"type": "string", "description": "Primary objective for this session."},
            "criteria": {
                "type": "array",
                "description": "Checklist of success criteria.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "text": {"type": "string"},
                        "done": {"type": "boolean"},
                    },
                    "required": ["text"],
                },
            },
            "status": {
                "type": "string",
                "enum": ["active", "achieved", "paused"],
                "description": "Goal lifecycle state.",
            },
        },
        "required": ["objective"],
    }

    def __init__(self, store: GoalStore) -> None:
        self._store = store

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        state = self._store.set(
            exec_ctx.session_id,
            str(payload.get("objective") or ""),
            criteria=payload.get("criteria"),
            status=str(payload.get("status") or "active"),
        )
        return {"goal": state.to_dict()}
