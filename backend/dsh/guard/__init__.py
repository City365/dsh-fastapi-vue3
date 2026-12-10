"""Loop and tool-call guard rails.

Counterpart of ``packages/guard/repeat-tool-reminder``.
"""

from __future__ import annotations

from .repeat_tool_reminder import (
    DEFAULT_ARGUMENTS_PREVIEW_CHARS,
    DEFAULT_EXCLUDE,
    DEFAULT_RESTART_AFTER,
    DEFAULT_THRESHOLDS,
    GENTLE_REMINDER,
    RepeatToolReminder,
    canonicalize_arguments,
    detailed_reminder,
)

__all__ = [
    "DEFAULT_ARGUMENTS_PREVIEW_CHARS",
    "DEFAULT_EXCLUDE",
    "DEFAULT_RESTART_AFTER",
    "DEFAULT_THRESHOLDS",
    "GENTLE_REMINDER",
    "RepeatToolReminder",
    "canonicalize_arguments",
    "detailed_reminder",
]
