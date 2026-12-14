"""Built-in DSH slash command registry and dispatcher.

Registers the standard DSH interactive slash commands (``/compact``, ``/plan``,
``/permission``, ``/fork``, ``/model``, ``/export``, ``/goal``, ``/clear``) and
executes them against the live application state.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from dsh.contracts import HarnessError
from dsh.goal import GoalStore
from dsh.plan.plan_mode import PlanManager
from dsh.plugins.context_insights import build_session_context_detail
from dsh.sandbox.permissions import PERMISSION_PRESETS, PermissionManager

CommandHandler = Callable[[Any, str, str], Any]


@dataclass(frozen=True)
class SlashCommandEntry:
    """Metadata describing one registered slash command."""

    name: str
    description: str
    usage: str
    argsHint: str = ""
    category: str = "session"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "usage": self.usage,
            "argsHint": self.argsHint,
            "category": self.category,
        }


def _resolve_permissions(state: Any) -> PermissionManager:
    existing = getattr(state, "permissions", None)
    if isinstance(existing, PermissionManager):
        return existing
    home = getattr(state, "home", None)
    manager = PermissionManager(home=Path(home) if home is not None else None)
    if state is not None:
        try:
            setattr(state, "permissions", manager)
        except AttributeError:
            pass
    return manager


def _resolve_plan_manager(state: Any) -> PlanManager:
    existing = getattr(state, "plan_manager", None) or getattr(state, "plans", None)
    if isinstance(existing, PlanManager):
        return existing
    home = getattr(state, "home", None) or Path.cwd() / ".dsh-home"
    manager = PlanManager(Path(home))
    if state is not None:
        try:
            setattr(state, "plan_manager", manager)
        except AttributeError:
            pass
    return manager


async def _cmd_compact(state: Any, session_id: str, args: str) -> dict[str, Any]:
    _ = args
    compact_fn = getattr(state, "compact_now", None)
    if not callable(compact_fn):
        return {
            "ok": False,
            "command": "compact",
            "message": "Compaction is not available in the current server state.",
        }
    try:
        result = compact_fn(session_id)
        if inspect.isawaitable(result):
            result = await result
    except HarnessError as error:
        return {
            "ok": False,
            "command": "compact",
            "message": error.message,
        }
    return {
        "ok": True,
        "command": "compact",
        "message": "Session context compacted.",
        "data": result,
    }


def _cmd_plan(state: Any, session_id: str, args: str) -> dict[str, Any]:
    manager = _resolve_plan_manager(state)
    cleaned = args.strip()
    lower = cleaned.lower()
    if lower in ("off", "exit", "stop", "cancel"):
        plan_state = manager.exit(session_id).to_dict()
        return {
            "ok": True,
            "command": "plan",
            "message": "已退出计划模式。",
            "data": plan_state,
        }
    if lower == "status" or (manager.is_active(session_id) and not cleaned):
        plan_state = manager.get_state(session_id)
        return {
            "ok": True,
            "command": "plan",
            "message": f'Plan mode status: {plan_state["status"]} (active={plan_state["active"]}).',
            "data": plan_state,
        }
    goal = "" if lower == "on" else cleaned
    plan_state = manager.enter(session_id, goal=goal).to_dict()
    return {
        "ok": True,
        "command": "plan",
        "message": "已进入计划模式。",
        "data": plan_state,
    }


def _cmd_permission(state: Any, session_id: str, args: str) -> dict[str, Any]:
    manager = _resolve_permissions(state)
    cleaned = args.strip()
    if not cleaned:
        current = manager.get_state(session_id)
        return {
            "ok": True,
            "command": "permission",
            "message": f'Current permission preset: {current["preset"]}.',
            "data": current,
        }
    if cleaned not in PERMISSION_PRESETS:
        return {
            "ok": False,
            "command": "permission",
            "message": f'Invalid permission preset "{cleaned}". Choose one of: {", ".join(PERMISSION_PRESETS)}.',
        }
    manager.set_preset(session_id, cleaned)
    updated = manager.get_state(session_id)
    return {
        "ok": True,
        "command": "permission",
        "message": f'Permission preset switched to "{cleaned}".',
        "data": updated,
    }


def _cmd_fork(state: Any, session_id: str, args: str) -> dict[str, Any]:
    fork_fn = getattr(state, "fork_session", None)
    if not callable(fork_fn):
        return {
            "ok": False,
            "command": "fork",
            "message": "Session forking is not available in the current server state.",
        }
    title = args.strip() or None
    try:
        forked = fork_fn(session_id, title=title)
    except HarnessError as error:
        return {
            "ok": False,
            "command": "fork",
            "message": error.message,
        }
    forked_id = getattr(forked, "id", "")
    header = getattr(forked, "header", None)
    forked_title = getattr(header, "title", None) if header is not None else None
    return {
        "ok": True,
        "command": "fork",
        "message": f'Forked session into "{forked_id}".',
        "data": {
            "sessionId": forked_id,
            "parentSessionId": session_id,
            "title": forked_title,
        },
    }


def _cmd_model(state: Any, session_id: str, args: str) -> dict[str, Any]:
    cleaned = args.strip()
    if not cleaned:
        session_fn = getattr(state, "session", None)
        model_fn = getattr(state, "_session_model", None)
        if callable(session_fn) and callable(model_fn):
            try:
                route = model_fn(session_fn(session_id))
                return {
                    "ok": True,
                    "command": "model",
                    "message": f'Current model: {route["provider"]}/{route["model"]}.',
                    "data": route,
                }
            except HarnessError as error:
                return {"ok": False, "command": "model", "message": error.message}
        settings = getattr(state, "settings", None)
        provider = getattr(settings, "provider", "deepseek") if settings is not None else "deepseek"
        model = getattr(settings, "model", "deepseek-flash") if settings is not None else "deepseek-flash"
        return {
            "ok": True,
            "command": "model",
            "message": f"Current model: {provider}/{model}.",
            "data": {"provider": provider, "model": model},
        }

    setter = getattr(state, "set_session_model", None)
    if not callable(setter):
        return {
            "ok": False,
            "command": "model",
            "message": "Model switching is not available in the current server state.",
        }
    provider: str | None = None
    model: str | None = cleaned
    if "/" in cleaned:
        left, right = cleaned.split("/", 1)
        provider = left.strip() or None
        model = right.strip() or None
    try:
        route = setter(session_id, provider=provider, model=model)
    except HarnessError as error:
        return {
            "ok": False,
            "command": "model",
            "message": error.message,
        }
    return {
        "ok": True,
        "command": "model",
        "message": f'Switched session model to {route["provider"]}/{route["model"]}.',
        "data": route,
    }


def _cmd_export(state: Any, session_id: str, args: str) -> dict[str, Any]:
    _ = args
    exporter = getattr(state, "export_jsonl", None)
    if not callable(exporter):
        return {
            "ok": False,
            "command": "export",
            "message": "Session export is not available in the current server state.",
        }
    try:
        raw = exporter(session_id)
    except HarnessError as error:
        return {
            "ok": False,
            "command": "export",
            "message": error.message,
        }
    return {
        "ok": True,
        "command": "export",
        "message": "Exported session as JSONL.",
        "data": {
            "sessionId": session_id,
            "jsonl": raw,
            "bytes": len(raw.encode("utf-8")),
        },
    }


def _cmd_goal(state: Any, session_id: str, args: str) -> dict[str, Any]:
    if hasattr(state, "session") and hasattr(state, "arm_goal"):
        state.session(session_id)
    store = getattr(state, "goals", None) or GoalStore(Path(state.home))
    cleaned = args.strip()
    existing = store.get(session_id)
    if not cleaned:
        current = existing.objective if existing else ""
        return {
            "ok": True,
            "command": "goal",
            "message": f"当前目标：{current}" if current else "当前会话还没有目标。",
            "data": {"sessionId": session_id, "goal": current},
        }
    def rejected(message: str) -> dict[str, Any]:
        return {"ok": False, "command": "goal", "message": message}

    limit = None
    if cleaned.startswith("--rounds "):
        _, _, suffix = cleaned.partition(" ")
        count, _, objective_text = suffix.partition(" ")
        if not count.isascii() or not count.isdigit() or len(count) > 5 or not 1 <= int(count) <= 10000:
            return rejected("请输入 1 到 10000 之间的轮次上限。")
        limit = int(count)
        cleaned = objective_text.strip()
        if not cleaned:
            return rejected("请输入目标内容。")
    action, _, rest = cleaned.partition(" ")
    editing = action == "edit"
    control = cleaned in ("pause", "resume", "clear")
    if getattr(state, "_is_subagent_session", lambda _: False)(session_id):
        return rejected("请在主会话管理目标。")
    if (control or editing) and not existing:
        return rejected("当前会话还没有目标。")
    if cleaned == "clear":
        store.clear(session_id)
        if hasattr(state, "cancel_goal"):
            state.cancel_goal(session_id)
        return {"ok": True, "command": "goal", "message": "目标已清除。", "data": {"goal": None}}
    if existing and existing.status == "achieved" and (control or editing):
        return rejected("目标已完成，请创建新目标。")
    if existing and not (editing or control) and existing.status != "achieved" and existing.id != "legacy":
        return rejected("已有未完成目标，请用 /goal edit 修改。")
    objective = rest.strip() if editing else existing.objective if control else cleaned
    if not objective:
        return rejected("请输入目标内容。")
    status = existing.status if editing else "paused" if cleaned == "pause" else "active"
    if limit and control:
        return rejected("调整轮次请使用 /goal --rounds 数量 edit 目标内容。")
    if cleaned == "pause" and existing.status != "active":
        return rejected("只能暂停活跃目标。")
    if cleaned == "resume" and existing.rounds >= existing.maxRounds:
        return rejected("目标轮次已耗尽。")
    store.set(session_id, objective, criteria=existing.criteria if editing or control else None,
              status=status, max_rounds=limit, new=not (editing or control), blocker=existing.blocker if editing else None)
    if cleaned == "pause" and hasattr(state, "cancel_goal"):
        state.cancel_goal(session_id)
    elif not editing and hasattr(state, "arm_goal"):
        if limit or state.agent_for(session_id).current_model().provider != "mock" or cleaned == "resume":
            state.arm_goal(session_id)
    cleaned = objective
    return {
        "ok": True,
        "command": "goal",
        "message": "已更新会话目标。",
        "data": {"sessionId": session_id, "goal": cleaned},
    }


def _cmd_context(state: Any, session_id: str, args: str) -> dict[str, Any]:
    _ = args
    try:
        detail = build_session_context_detail(state, session_id)
    except HarnessError as error:
        return {
            "ok": False,
            "command": "context",
            "message": error.message,
        }
    cur = detail.get("currentContext", {})
    total = int(cur.get("totalTokens", 0))
    limit = int(cur.get("contextLimit", 131072))
    pct = cur.get("occupancyPct", 0)
    return {
        "ok": True,
        "command": "context",
        "message": f"当前上下文占用约 {total:,} / {limit:,} tokens ({pct}%)。",
        "data": detail,
    }


def _cmd_clear(state: Any, session_id: str, args: str) -> dict[str, Any]:
    _ = args
    creator = getattr(state, "create_session", None)
    if not callable(creator):
        return {
            "ok": False,
            "command": "clear",
            "message": "Creating a new session is not available in the current server state.",
        }
    cwd: str | None = None
    session_fn = getattr(state, "session", None)
    if callable(session_fn):
        try:
            existing = session_fn(session_id)
            header = getattr(existing, "header", None)
            header_cwd = getattr(header, "cwd", None) if header is not None else None
            if isinstance(header_cwd, str) and header_cwd.strip():
                cwd = header_cwd
        except HarnessError:
            pass
    try:
        created = creator(cwd=cwd)
    except HarnessError as error:
        return {
            "ok": False,
            "command": "clear",
            "message": error.message,
        }
    new_id = getattr(created, "id", "")
    return {
        "ok": True,
        "command": "clear",
        "message": f'Created new blank session "{new_id}".',
        "data": {"sessionId": new_id},
    }


_DEFAULT_COMMANDS: tuple[tuple[SlashCommandEntry, CommandHandler], ...] = (
    (
        SlashCommandEntry(
            name="compact",
            description="压缩当前会话上下文",
            usage="/compact",
            argsHint="",
            category="session",
        ),
        _cmd_compact,
    ),
    (
        SlashCommandEntry(
            name="plan",
            description="进入或查看计划模式",
            usage="/plan [goal]",
            argsHint="[goal]",
            category="workflow",
        ),
        _cmd_plan,
    ),
    (
        SlashCommandEntry(
            name="permission",
            description="切换权限预设 (read-only / workspace-write / danger-full-access)",
            usage="/permission [read-only|workspace-write|danger-full-access]",
            argsHint="[preset]",
            category="safety",
        ),
        _cmd_permission,
    ),
    (
        SlashCommandEntry(
            name="fork",
            description="从当前位置创建会话分支",
            usage="/fork [title]",
            argsHint="[title]",
            category="session",
        ),
        _cmd_fork,
    ),
    (
        SlashCommandEntry(
            name="model",
            description="切换当前会话模型",
            usage="/model [provider/]model",
            argsHint="[provider/]model",
            category="model",
        ),
        _cmd_model,
    ),
    (
        SlashCommandEntry(
            name="export",
            description="导出当前会话为 JSONL",
            usage="/export",
            argsHint="",
            category="session",
        ),
        _cmd_export,
    ),
    (
        SlashCommandEntry(
            name="goal",
            description="查看或更新会话目标",
            usage="/goal [text]",
            argsHint="[text]",
            category="workflow",
        ),
        _cmd_goal,
    ),
    (
        SlashCommandEntry(
            name="context",
            description="查看当前会话的上下文构成、Token 占比与近期演变",
            usage="/context",
            argsHint="",
            category="plugin",
        ),
        _cmd_context,
    ),
    (
        SlashCommandEntry(
            name="clear",
            description="新建空白会话",
            usage="/clear",
            argsHint="",
            category="session",
        ),
        _cmd_clear,
    ),
)


class SlashCommandRegistry:
    """Registry and async dispatcher for DSH interactive slash commands."""

    def __init__(self, *, register_defaults: bool = True) -> None:
        self._entries: dict[str, SlashCommandEntry] = {}
        self._handlers: dict[str, CommandHandler] = {}
        if register_defaults:
            for entry, handler in _DEFAULT_COMMANDS:
                self.register(entry, handler)

    def register(
        self,
        entry: SlashCommandEntry,
        handler: CommandHandler,
    ) -> Callable[[], None]:
        """Register one slash command and return an unregister disposer."""
        key = entry.name.strip().lstrip("/").lower()
        normalized = SlashCommandEntry(
            name=key,
            description=entry.description,
            usage=entry.usage,
            argsHint=entry.argsHint,
            category=entry.category,
        )
        self._entries[key] = normalized
        self._handlers[key] = handler

        def _dispose() -> None:
            if self._entries.get(key) is normalized:
                self._entries.pop(key, None)
                self._handlers.pop(key, None)

        return _dispose

    def get(self, name: str) -> SlashCommandEntry | None:
        """Look up metadata for one command name (with or without leading ``/``)."""
        key = name.strip().lstrip("/").lower()
        return self._entries.get(key)

    def list_commands(self) -> list[dict[str, Any]]:
        """List all registered slash commands in registration order."""
        return [entry.to_dict() for entry in self._entries.values()]

    async def execute_command(
        self,
        state: Any,
        session_id: str,
        name: str,
        args: str = "",
    ) -> dict[str, Any]:
        """Dispatch a registered slash command and return ``{ok, command, message, data?}``."""
        key = name.strip().lstrip("/").lower()
        handler = self._handlers.get(key)
        if handler is None:
            return {
                "ok": False,
                "command": key,
                "message": f'Unknown slash command "/{key}".',
            }
        result = handler(state, session_id, args)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, dict):
            return result
        return {
            "ok": True,
            "command": key,
            "message": str(result),
        }


__all__ = [
    "CommandHandler",
    "SlashCommandEntry",
    "SlashCommandRegistry",
]
