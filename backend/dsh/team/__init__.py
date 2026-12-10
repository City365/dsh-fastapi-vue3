"""Agent team shared task board package (1:1 port of ``packages/team``)."""

from .board import (
    TEAM_COORDINATION_PROMPT,
    TEAM_TOOL_NAMES,
    TeamBoard,
    TeamMessage,
    TeamTask,
    TeamTaskCreateTool,
    TeamTaskListTool,
    TeamTaskStatus,
    TeamTaskUpdateTool,
)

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
