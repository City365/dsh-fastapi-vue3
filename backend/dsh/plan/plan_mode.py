"""Plan mode state management and ``enter_plan_mode`` / ``exit_plan_mode`` tools.

Persists each session's plan markdown at ``<home>/sessions/<session_id>/plan.md``
and coordinates interactive user approval before transitioning from planning
back to implementation.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from dsh.contracts import ContentBlock, HarnessError, TextBlock, ToolDefinition, ToolRunContext

logger = logging.getLogger("dsh.plan.plan_mode")

PlanStatus = Literal["idle", "drafting", "awaiting_approval", "approved", "rejected"]
PlanDecisionKind = Literal["approve", "revise", "reject"]

_PLAN_DECISIONS: frozenset[str] = frozenset({"approve", "revise", "reject"})
Subscriber = Callable[[dict[str, Any]], Any]


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class PlanState:
    """In-memory state of one session's plan mode."""

    sessionId: str
    active: bool = False
    planPath: str = ""
    content: str = ""
    status: PlanStatus = "idle"
    feedback: str | None = None
    summary: str = ""
    updatedAt: int = field(default_factory=_now_ms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessionId": self.sessionId,
            "active": self.active,
            "planPath": self.planPath,
            "content": self.content,
            "status": self.status,
            "feedback": self.feedback,
            "summary": self.summary,
            "updatedAt": self.updatedAt,
        }


class PlanManager:
    """Tracks per-session plan mode state, disk persistence, and exit approval."""

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self._states: dict[str, PlanState] = {}
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._subscribers: list[Subscriber] = []

    def plan_path(self, session_id: str) -> Path:
        """Return the canonical markdown path for ``session_id``'s plan."""
        return self.home / "sessions" / session_id / "plan.md"

    def _notify(self, event: dict[str, Any]) -> None:
        for callback in list(self._subscribers):
            try:
                callback(event)
            except Exception:  # noqa: BLE001 - subscriber errors must not break plan flow
                logger.debug("plan subscriber raised", exc_info=True)

    def subscribe(self, callback: Subscriber) -> Callable[[], None]:
        """Subscribe to plan lifecycle notifications."""
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            try:
                self._subscribers.remove(callback)
            except ValueError:
                pass

        return _unsubscribe

    def _load_disk_content(self, path: Path) -> str | None:
        if not path.is_file():
            return None
        try:
            return path.read_text(encoding="utf-8")
        except OSError as error:
            logger.warning("failed to read plan file %s: %s", path, error)
            return None

    def _write_disk_content(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def get(self, session_id: str) -> PlanState:
        """Return the plan state for ``session_id``, lazy-loading ``plan.md``."""
        path = self.plan_path(session_id)
        state = self._states.get(session_id)
        if state is None:
            disk_content = self._load_disk_content(path)
            state = PlanState(
                sessionId=session_id,
                active=False,
                planPath=str(path),
                content=disk_content or "",
                status="idle",
                feedback=None,
                updatedAt=int(path.stat().st_mtime * 1000) if disk_content is not None else _now_ms(),
            )
            self._states[session_id] = state
        else:
            state.planPath = str(path)
            if not state.content:
                disk_content = self._load_disk_content(path)
                if disk_content:
                    state.content = disk_content
        return state

    def get_state(self, session_id: str) -> dict[str, Any]:
        """Return a serializable dictionary for ``session_id``'s plan."""
        return self.get(session_id).to_dict()

    def is_active(self, session_id: str) -> bool:
        """Whether ``session_id`` is currently in plan mode."""
        return self.get(session_id).active

    def enter(self, session_id: str, goal: str = "") -> PlanState:
        """Enter plan mode for ``session_id`` and initialize ``plan.md`` if needed."""
        state = self.get(session_id)
        path = self.plan_path(session_id)
        state.active = True
        state.status = "drafting"
        state.feedback = None
        state.planPath = str(path)
        state.updatedAt = _now_ms()

        cleaned_goal = goal.strip()
        if cleaned_goal and not state.content.strip():
            state.content = f"# Plan\n\n## Goal\n\n{cleaned_goal}\n"
            self._write_disk_content(path, state.content)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            if state.content and not path.is_file():
                self._write_disk_content(path, state.content)

        self._notify(
            {
                "type": "plan/entered",
                "sessionId": session_id,
                "plan": state.to_dict(),
            }
        )
        return state

    def exit(self, session_id: str) -> PlanState:
        """Exit plan mode immediately without deleting the saved plan file."""
        state = self.get(session_id)
        state.active = False
        state.status = "idle"
        state.updatedAt = _now_ms()
        self._notify(
            {
                "type": "plan/exited",
                "sessionId": session_id,
                "plan": state.to_dict(),
            }
        )
        return state

    def update_plan(self, session_id: str, content: str) -> PlanState:
        """Persist updated markdown content to ``plan.md``."""
        state = self.get(session_id)
        path = self.plan_path(session_id)
        self._write_disk_content(path, content)
        state.content = content
        state.planPath = str(path)
        if state.status == "idle":
            state.status = "drafting"
        state.updatedAt = _now_ms()
        self._notify(
            {
                "type": "plan/updated",
                "sessionId": session_id,
                "plan": state.to_dict(),
            }
        )
        return state

    async def request_exit_approval(
        self,
        session_id: str,
        content: str = "",
        summary: str = "",
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Submit the drafted plan for user approval and suspend until decided."""
        state = self.get(session_id)
        path = self.plan_path(session_id)
        if content:
            self._write_disk_content(path, content)
            state.content = content
        elif not state.content:
            disk_content = self._load_disk_content(path)
            if disk_content:
                state.content = disk_content

        state.active = True
        state.status = "awaiting_approval"
        state.summary = summary.strip()
        state.feedback = None
        state.planPath = str(path)
        state.updatedAt = _now_ms()

        previous = self._pending.pop(session_id, None)
        if previous is not None and not previous.done():
            previous.cancel()

        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[session_id] = future

        self._notify(
            {
                "type": "plan/exit_requested",
                "sessionId": session_id,
                "plan": state.to_dict(),
            }
        )

        try:
            if timeout_s is not None and timeout_s > 0:
                return await asyncio.wait_for(future, timeout=timeout_s)
            return await future
        except asyncio.TimeoutError:
            self._pending.pop(session_id, None)
            state.status = "drafting"
            state.feedback = "plan approval timed out"
            state.updatedAt = _now_ms()
            return {
                "decision": "revise",
                "approved": False,
                "feedback": state.feedback,
                "plan": state.to_dict(),
            }
        except asyncio.CancelledError:
            if self._pending.get(session_id) is future:
                self._pending.pop(session_id, None)
            raise

    def decide(
        self,
        session_id: str,
        decision: PlanDecisionKind,
        feedback: str = "",
    ) -> dict[str, Any]:
        """Record the user's plan decision (``approve``, ``revise``, or ``reject``)."""
        if decision not in _PLAN_DECISIONS:
            raise HarnessError(
                'plan decision must be one of: approve, revise, reject',
                "INVALID_PLAN_DECISION",
                details={"decision": decision},
            )
        state = self.get(session_id)
        cleaned_feedback = feedback.strip()
        state.feedback = cleaned_feedback or None
        if decision == "approve":
            state.active = False
            state.status = "approved"
        elif decision == "revise":
            state.active = True
            state.status = "drafting"
        else:
            state.active = False
            state.status = "rejected"
        state.updatedAt = _now_ms()

        payload = {
            "decision": decision,
            "approved": decision == "approve",
            "feedback": cleaned_feedback,
            "plan": state.to_dict(),
        }
        future = self._pending.pop(session_id, None)
        if future is not None and not future.done():
            future.set_result(payload)

        self._notify(
            {
                "type": "plan/decided",
                "sessionId": session_id,
                "decision": decision,
                "feedback": cleaned_feedback,
                "plan": state.to_dict(),
            }
        )
        return payload


class EnterPlanModeTool(ToolDefinition):
    """Tool that transitions a session into read-only planning mode."""

    name = "enter_plan_mode"
    result_card = "plan"
    description = (
        "Enter plan mode for the current session. While in plan mode, workspace "
        "mutations and shell execution are blocked except edits to the session plan file."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "goal": {
                "type": "string",
                "description": "Optional summary of the planning goal.",
            }
        },
    }

    def __init__(self, manager: PlanManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        goal = args.get("goal", "") if isinstance(args, dict) else ""
        if not isinstance(goal, str):
            goal = str(goal)
        state = self._manager.enter(exec_ctx.session_id, goal=goal)
        return state.to_dict()

    def render(self, args: Any, value: Any) -> list[ContentBlock]:
        if not isinstance(value, dict):
            return super().render(args, value)
        plan_path = value.get("planPath", "")
        return [
            TextBlock(
                text=(
                    f"Entered plan mode. Draft or update the implementation plan at `{plan_path}`. "
                    "Non-plan file writes and command execution are disabled until you call "
                    "`exit_plan_mode` and the user approves the plan."
                )
            )
        ]

    def presentation_meta(self, args: Any, value: Any) -> dict[str, Any] | None:
        return value if isinstance(value, dict) else None


class ExitPlanModeTool(ToolDefinition):
    """Tool that submits the drafted plan for user approval and exits plan mode."""

    name = "exit_plan_mode"
    result_card = "plan"
    description = (
        "Submit the completed implementation plan for user review and wait for "
        "approval, revision feedback, or rejection."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "content": {
                "type": "string",
                "description": "Full markdown content of the plan (optional if already saved to plan.md).",
            },
            "summary": {
                "type": "string",
                "description": "Brief summary of the proposed plan.",
            },
        },
    }

    def __init__(self, manager: PlanManager) -> None:
        self._manager = manager

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        content = ""
        summary = ""
        if isinstance(args, dict):
            raw_content = args.get("content")
            if isinstance(raw_content, str):
                content = raw_content
            raw_summary = args.get("summary")
            if isinstance(raw_summary, str):
                summary = raw_summary
        return await self._manager.request_exit_approval(
            exec_ctx.session_id,
            content=content,
            summary=summary,
        )

    def render(self, args: Any, value: Any) -> list[ContentBlock]:
        if not isinstance(value, dict):
            return super().render(args, value)
        decision = value.get("decision")
        feedback = str(value.get("feedback") or "").strip()
        suffix = f" Feedback: {feedback}" if feedback else ""
        if decision == "approve":
            return [
                TextBlock(
                    text=f"Plan approved. Plan mode is now exited and you may proceed with implementation.{suffix}"
                )
            ]
        if decision == "revise":
            return [
                TextBlock(
                    text=f"User requested revisions to the plan. Remain in plan mode and update the plan.{suffix}"
                )
            ]
        return [
            TextBlock(
                text=f"Plan was rejected and plan mode has been exited. Do not proceed with the rejected plan.{suffix}"
            )
        ]

    def presentation_meta(self, args: Any, value: Any) -> dict[str, Any] | None:
        return value if isinstance(value, dict) else None


__all__ = [
    "EnterPlanModeTool",
    "ExitPlanModeTool",
    "PlanDecisionKind",
    "PlanManager",
    "PlanState",
    "PlanStatus",
]
