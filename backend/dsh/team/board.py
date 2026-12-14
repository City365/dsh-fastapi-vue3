"""Shared per-session team task board and message feed.

1:1 port of ``packages/team``: persists tasks and team messages to
``<home>/teams/<session_id>.json`` and exposes ``team_task_create``,
``team_task_update``, and ``team_task_list`` tools.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import quote

from dsh.contracts import HarnessError, ToolDefinition, ToolRunContext

__all__ = [
    "TEAM_COORDINATION_PROMPT",
    "TEAM_TOOL_NAMES",
    "TeamBoard",
    "TeamMessage",
    "TeamTask",
    "TeamTaskCreateTool",
    "TeamTaskListTool",
    "TeamTaskStatus",
    "TeamTaskUpdateTool",
]

TEAM_TOOL_NAMES: frozenset[str] = frozenset(
    {"team_task_create", "team_task_update", "team_task_list", "team_task_get"}
)

TEAM_COORDINATION_PROMPT = """\
Agent Team Collaboration Mode is ENABLED for this session.
You and your delegated subagents share a persistent team task board (`team_task_create`, \
`team_task_update`, `team_task_list`).
- Break complex multi-agent work into explicit shared tasks with clear owners and dependencies before or while delegating via `invoke_subagent`.
- Update task status (`pending` -> `in_progress` -> `completed` or `blocked`) and record concise `result` summaries so every teammate and the user can track progress.
- Use team_task_get for current revision. Claim ready work with owner self and status in_progress. Assignment does not wake agents.
- Check `team_task_list` to coordinate handoffs and avoid duplicate work across teammates.\
"""

TeamTaskStatus = Literal["pending", "in_progress", "completed", "blocked"]
_VALID_STATUSES = frozenset({"pending", "in_progress", "completed", "blocked"})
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
class TeamTask:
    """One shared task item on a session's team board."""

    id: str
    title: str
    description: str = ""
    status: TeamTaskStatus = "pending"
    owner: str | None = None
    revision: int = 1
    dependencies: list[str] = field(default_factory=list)
    result: str | None = None
    createdAt: int = field(default_factory=_now_ms)
    updatedAt: int = field(default_factory=_now_ms)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to camelCase JSON."""
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "status": self.status,
            "owner": self.owner,
            "revision": self.revision,
            "dependencies": list(self.dependencies),
            "result": self.result,
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TeamTask":
        """Rehydrate from persisted JSON."""
        status = str(raw.get("status", "pending"))
        if status not in _VALID_STATUSES:
            status = "pending"
        return cls(
            id=str(raw["id"]),
            title=str(raw.get("title", "")),
            description=str(raw.get("description", "")),
            status=status,  # type: ignore[arg-type]
            owner=raw.get("owner"),
            revision=int(raw.get("revision", 1)),
            dependencies=[str(d) for d in raw.get("dependencies", [])],
            result=raw.get("result"),
            createdAt=int(raw.get("createdAt", _now_ms())),
            updatedAt=int(raw.get("updatedAt", _now_ms())),
        )


@dataclass
class TeamMessage:
    """One coordination message posted to a session's team feed."""

    id: str
    sender: str
    recipient: str | None
    content: str
    createdAt: int = field(default_factory=_now_ms)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to camelCase JSON."""
        return {
            "id": self.id,
            "sender": self.sender,
            "recipient": self.recipient,
            "content": self.content,
            "createdAt": self.createdAt,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TeamMessage":
        """Rehydrate from persisted JSON."""
        return cls(
            id=str(raw["id"]),
            sender=str(raw.get("sender", "system")),
            recipient=raw.get("recipient"),
            content=str(raw.get("content", "")),
            createdAt=int(raw.get("createdAt", _now_ms())),
        )


class TeamBoard:
    """File-persisted shared task board, message feed, and per-session team mode."""

    def __init__(self, home: Path) -> None:
        self._dir = Path(home) / "teams"
        self._modes_path = self._dir / "modes.json"
        self._modes: dict[str, bool] = {}
        self._root_resolver: Callable[[str], str] | None = None
        self._load_modes()

    def set_root_resolver(self, resolver: Callable[[str], str] | None) -> None:
        """Bind a resolver that maps any child subagent session ID to its root session ID."""
        self._root_resolver = resolver

    def resolve_scope(self, session_id: str) -> str:
        """Resolve the shared root session ID that owns ``session_id``'s team board."""
        if self._root_resolver is not None:
            try:
                resolved = self._root_resolver(session_id)
                if isinstance(resolved, str) and resolved:
                    return resolved
            except Exception:  # noqa: BLE001 - fall back to session_id on transient lookup failure
                pass
        return session_id

    def _load_modes(self) -> None:
        if not self._modes_path.is_file():
            return
        try:
            raw = json.loads(self._modes_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            modes = raw.get("modes", raw)
            if isinstance(modes, dict):
                for sid, val in modes.items():
                    if isinstance(sid, str) and isinstance(val, bool):
                        self._modes[sid] = val

    def _save_modes(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        tmp = self._modes_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"modes": dict(self._modes)}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self._modes_path)

    def is_mode_enabled(self, session_id: str) -> bool:
        """Return whether Agent Team Collaboration Mode is enabled for ``session_id`` (default ``False``)."""
        root_id = self.resolve_scope(session_id)
        return bool(self._modes.get(root_id, False))

    def set_mode_enabled(self, session_id: str, enabled: bool) -> dict[str, Any]:
        """Persist Agent Team Collaboration Mode on the owning root session."""
        root_id = self.resolve_scope(session_id)
        self._modes[root_id] = bool(enabled)
        self._save_modes()
        return self.get_mode_state(session_id)

    def get_mode_state(self, session_id: str) -> dict[str, Any]:
        """Return the serializable team-mode state for ``session_id``."""
        root_id = self.resolve_scope(session_id)
        return {
            "sessionId": session_id,
            "rootSessionId": root_id,
            "enabled": bool(self._modes.get(root_id, False)),
            "inherited": root_id != session_id,
        }

    def _path(self, session_id: str) -> Path:
        return self._dir / f"{_safe_filename(self.resolve_scope(session_id))}.json"

    def _load(self, session_id: str) -> tuple[list[TeamTask], list[TeamMessage]]:
        path = self._path(session_id)
        if not path.is_file():
            return [], []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return [], []
        tasks = [TeamTask.from_dict(item) for item in data.get("tasks", []) if isinstance(item, dict) and "id" in item]
        messages = [
            TeamMessage.from_dict(item)
            for item in data.get("messages", [])
            if isinstance(item, dict) and "id" in item
        ]
        return tasks, messages

    def _save(self, session_id: str, tasks: list[TeamTask], messages: list[TeamMessage]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        path = self._path(session_id)
        payload = {
            "sessionId": self.resolve_scope(session_id),
            "tasks": [t.to_dict() for t in tasks],
            "messages": [m.to_dict() for m in messages],
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def list_tasks(self, session_id: str) -> list[TeamTask]:
        """Return all tasks for ``session_id``."""
        tasks, _ = self._load(session_id)
        return tasks

    def get_task(self, session_id: str, task_id: str) -> TeamTask:
        """Return a single task or raise ``TEAM_TASK_NOT_FOUND``."""
        for task in self.list_tasks(session_id):
            if task.id == task_id:
                return task
        raise HarnessError(f'team task "{task_id}" not found', "TEAM_TASK_NOT_FOUND")

    resolve_member: Callable[[str, str], str] | None = None

    def _owner(self, sid: str, name: str | None) -> str | None:
        if not name:
            return None
        if name == "self":
            return sid
        if name == "lead":
            return self.resolve_scope(sid)
        return self.resolve_member(sid, name) if self.resolve_member else name

    @staticmethod
    def _validate(task: TeamTask, tasks: list[TeamTask]) -> None:
        index = {item.id: item for item in tasks}
        remaining = list(task.dependencies)
        seen = set()
        while remaining:
            dep = remaining.pop()
            if dep == task.id or dep not in index:
                raise HarnessError("任务依赖不存在或形成循环", "INVALID_REQUEST")
            if dep in seen:
                continue
            seen.add(dep)
            if task.status in ("in_progress", "completed") and index[dep].status != "completed":
                raise HarnessError("依赖任务尚未完成", "TEAM_CONFLICT")
            remaining.extend(index[dep].dependencies)

    def create_task(
        self,
        session_id: str,
        title: str,
        *,
        description: str = "",
        owner: str | None = None,
        dependencies: list[str] | None = None,
        status: str = "pending",
    ) -> TeamTask:
        """Create and persist a new task on ``session_id``'s board."""
        if not title or not title.strip():
            raise HarnessError("task title must be non-empty", "INVALID_REQUEST")
        if status not in _VALID_STATUSES:
            raise HarnessError(f'invalid task status "{status}"', "INVALID_REQUEST")

        tasks, messages = self._load(session_id)
        now = _now_ms()
        task = TeamTask(
            id=f"task_{uuid.uuid4().hex[:8]}",
            title=title.strip(),
            description=description,
            status=status,  # type: ignore[arg-type]
            owner=self._owner(session_id, owner),
            dependencies=[str(dep) for dep in (dependencies or [])],
            result=None,
            createdAt=now,
            updatedAt=now,
        )
        self._validate(task, tasks)
        if session_id != self.resolve_scope(session_id) and task.owner not in (None, session_id):
            raise HarnessError("成员只能认领自己的任务", "TEAM_CONFLICT")
        tasks.append(task)
        self._save(session_id, tasks, messages)
        return task

    def update_task(
        self,
        session_id: str,
        task_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        status: str | None = None,
        owner: str | None = None,
        dependencies: list[str] | None = None,
        result: str | None = None,
        revision: int | None = None,
    ) -> TeamTask:
        """Update fields of an existing task and persist."""
        if status is not None and status not in _VALID_STATUSES:
            raise HarnessError(f'invalid task status "{status}"', "INVALID_REQUEST")

        tasks, messages = self._load(session_id)
        for task in tasks:
            if task.id == task_id:
                if revision is not None and revision != task.revision:
                    raise HarnessError("任务已更新，请刷新后再操作", "TEAM_CONFLICT")
                target = self._owner(session_id, owner) if owner is not None else task.owner
                if session_id != self.resolve_scope(session_id):
                    if task.owner not in (None, session_id) or target != session_id:
                        raise HarnessError("只能认领空闲任务或更新自己的任务", "TEAM_CONFLICT")
                    if task.owner is None and (task.status != "pending" or status != "in_progress"):
                        raise HarnessError("请先认领就绪任务", "TEAM_CONFLICT")
                if title is not None:
                    if not title.strip():
                        raise HarnessError("task title must be non-empty", "INVALID_REQUEST")
                    task.title = title.strip()
                if description is not None:
                    task.description = description
                if status is not None:
                    task.status = status  # type: ignore[assignment]
                if owner is not None:
                    task.owner = target
                if dependencies is not None:
                    task.dependencies = [str(d) for d in dependencies]
                if result is not None:
                    task.result = result
                self._validate(task, tasks)
                task.revision += 1
                task.updatedAt = max(task.updatedAt + 1, _now_ms())
                self._save(session_id, tasks, messages)
                return task
        raise HarnessError(f'team task "{task_id}" not found', "TEAM_TASK_NOT_FOUND")

    def list_messages(self, session_id: str) -> list[TeamMessage]:
        """Return the team message feed for ``session_id``."""
        _, messages = self._load(session_id)
        return messages

    def post_message(
        self,
        session_id: str,
        sender: str,
        content: str,
        *,
        recipient: str | None = None,
    ) -> TeamMessage:
        """Append a message to the team feed and persist."""
        if not content or not content.strip():
            raise HarnessError("message content must be non-empty", "INVALID_REQUEST")
        tasks, messages = self._load(session_id)
        msg = TeamMessage(
            id=f"tmsg_{uuid.uuid4().hex[:8]}",
            sender=sender.strip() or "agent",
            recipient=recipient,
            content=content,
            createdAt=_now_ms(),
        )
        messages.append(msg)
        self._save(session_id, tasks, messages)
        return msg


# ---------------------------------------------------------------------------
# Model-facing tools
# ---------------------------------------------------------------------------


class TeamTaskCreateTool(ToolDefinition):
    """Create a task on the session's shared team board."""

    name = "team_task_create"
    description = "Create a new shared task on the session team board."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Short imperative task title."},
            "description": {"type": "string", "description": "Detailed task description."},
            "owner": {"type": "string", "description": "Optional owner agent name."},
            "dependencies": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of prerequisite task IDs.",
            },
            "status": {
                "type": "string",
                "enum": ["pending", "in_progress", "completed", "blocked"],
            },
        },
        "required": ["title"],
    }

    def __init__(self, board: TeamBoard) -> None:
        self._board = board

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        task = self._board.create_task(
            exec_ctx.session_id,
            str(payload.get("title") or ""),
            description=str(payload.get("description") or ""),
            owner=("self" if payload.get("owner") and self._board.resolve_scope(exec_ctx.session_id)
                   != exec_ctx.session_id else payload.get("owner")),
            dependencies=payload.get("dependencies"),
            status=str(payload.get("status") or "pending"),
        )
        return {"task": task.to_dict()}


class TeamTaskUpdateTool(ToolDefinition):
    """Update status, owner, or result of a shared team task."""

    name = "team_task_update"
    description = "Update an existing task on the session team board."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "revision": {"type": "integer"},
            "taskId": {"type": "string", "description": "Identifier of the task to update."},
            "title": {"type": "string"},
            "description": {"type": "string"},
            "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "blocked"]},
            "owner": {"type": "string"},
            "dependencies": {"type": "array", "items": {"type": "string"}},
            "result": {"type": "string"},
        },
        "required": ["taskId", "revision"],
    }

    def __init__(self, board: TeamBoard) -> None:
        self._board = board

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        if type(payload.get("revision")) is not int:
            raise HarnessError("Read the task revision before updating", "INVALID_REQUEST")
        task = self._board.update_task(
            exec_ctx.session_id, str(payload.get("taskId") or ""), revision=payload["revision"],
            title=payload.get("title"),
            description=payload.get("description"),
            status=payload.get("status"),
            owner=payload.get("owner"),
            dependencies=payload.get("dependencies"),
            result=payload.get("result"),
        )
        return {"task": task.to_dict()}


class TeamTaskListTool(ToolDefinition):
    """List all tasks and messages on the session's shared team board."""

    name = "team_task_list"
    description = "List all tasks on the session team board."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "owner": {"type": "string"}, "unowned": {"type": "boolean"},
            "status": {"type": "string"}, "ready": {"type": "boolean"},
        },
    }

    def __init__(self, board: TeamBoard) -> None:
        self._board = board

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        tasks = self._board.list_tasks(exec_ctx.session_id)
        messages = self._board.list_messages(exec_ctx.session_id)
        filters = args or {}
        if "owner" in filters and "unowned" in filters:
            raise HarnessError("Use either owner or unowned", "INVALID_REQUEST")
        done = {t.id for t in tasks if t.status == "completed"}
        if "owner" in filters:
            owner = self._board._owner(exec_ctx.session_id, filters["owner"])
            tasks = [t for t in tasks if t.owner == owner]
        if "unowned" in filters:
            tasks = [t for t in tasks if (t.owner is None) == filters["unowned"]]
        if "status" in filters:
            tasks = [t for t in tasks if t.status == filters["status"]]
        if "ready" in filters:
            tasks = [t for t in tasks if (t.status == "pending" and set(t.dependencies) <= done) == filters["ready"]]
        return {
            "tasks": [t.to_dict() for t in tasks],
            "messages": [m.to_dict() for m in messages],
        }

    def is_concurrency_safe(self, args: Any) -> bool:
        return True


class TeamTaskGetTool(TeamTaskListTool):
    name = "team_task_get"
    description = "Read a shared task, including owner, dependencies and revision."
    parameters = {"type": "object", "properties": {"taskId": {"type": "string"}}, "required": ["taskId"]}

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        return {"task": self._board.get_task(exec_ctx.session_id, args["taskId"]).to_dict()}
