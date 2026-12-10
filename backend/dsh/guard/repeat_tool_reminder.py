"""Per-session detector for consecutive identical or near-identical tool calls.

1:1 port of ``packages/guard/repeat-tool-reminder/src/index.ts``.

Tracks consecutive model-direct calls per session:

* Thresholds default to ``[3, 5, 8]``: the first threshold injects the gentle
  reminder; subsequent thresholds inject the detailed reminder naming the tool,
  consecutive count, and bounded canonical arguments.
* ``exclude`` defaults to ``{"todo_write", "team_task_update", "update_goal"}``
  and is transparent to the chain (neither counts nor resets).
* ``restart_after`` defaults to ``{"wait_agent", "job_output", "ask_user_question"}``:
  a successful call matching ``restart_after`` resets the chain without
  counting; a failed call is counted like any other call.
* Wildcard ``*`` patterns are supported in ``include``, ``exclude``, and
  ``restart_after``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from ..contracts.messages import TextBlock, UserMessage, UserSource, create_user_message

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

DEFAULT_THRESHOLDS: tuple[int, ...] = (3, 5, 8)
"""Consecutive-repeat counts that trigger a reminder."""

DEFAULT_EXCLUDE: frozenset[str] = frozenset({"todo_write", "team_task_update", "update_goal"})
"""Tools transparent to the repeat chain (neither count nor reset)."""

DEFAULT_RESTART_AFTER: frozenset[str] = frozenset({"wait_agent", "job_output", "ask_user_question"})
"""Tools whose successful completion resets the repeat chain without counting."""

DEFAULT_ARGUMENTS_PREVIEW_CHARS = 500
"""Maximum characters of canonical arguments quoted in the detailed reminder."""

GENTLE_REMINDER = (
    "You are repeating the exact same tool call with identical arguments. "
    "Carefully analyze the previous result before calling again: if the task is "
    "not complete, try a different approach or different arguments instead of "
    "repeating the call."
)
"""First-threshold reminder matching ``packages/guard/repeat-tool-reminder``."""


def detailed_reminder(tool_name: str, count: int, canonical_arguments: str) -> str:
    """Render the detailed escalation reminder for thresholds beyond the first.

    :param tool_name: repeated tool name.
    :param count: consecutive invocation count.
    :param canonical_arguments: bounded canonical JSON arguments string.
    :returns: reminder text.
    """
    return (
        "Repeated tool call detected:\n"
        f"- tool: {tool_name}\n"
        f"- consecutive_calls: {count}\n"
        f"- arguments: {canonical_arguments}\n"
        "The repeated calls are not making progress. Do not call this tool with "
        "these exact arguments again. Inspect the latest result and choose a "
        "different action, different arguments, or finish the task if enough "
        "evidence has been gathered."
    )


def _sort_json_value(value: Any) -> Any:
    """Deep key-sort a JSON-like value so object property order is canonical."""
    if isinstance(value, list):
        return [_sort_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _sort_json_value(value[key]) for key in sorted(value.keys(), key=str)}
    return value


def canonicalize_arguments(arguments: Any) -> str:
    """Produce a canonical JSON representation for identical/near-identical comparison.

    Handles both parsed mappings and raw JSON strings so formatting differences
    (whitespace, property ordering) canonicalize identically.

    :param arguments: tool call arguments (dict, JSON string, or scalar).
    :returns: compact canonical JSON text.
    """
    value = arguments
    if isinstance(arguments, str):
        stripped = arguments.strip()
        if stripped == "":
            value = {}
        else:
            try:
                value = json.loads(stripped)
            except ValueError:
                value = stripped
    return json.dumps(_sort_json_value(value), ensure_ascii=False, separators=(",", ":"))


def _preview_arguments(canonical: str, cap: int) -> str:
    if len(canonical) <= cap:
        return canonical
    return f"{canonical[:cap]}… (+{len(canonical) - cap} more chars)"


def _compile_wildcard(pattern: str) -> re.Pattern[str]:
    """Compile one ``*``-wildcard pattern to an anchored regular expression."""
    escaped = re.escape(pattern).replace(r"\*", ".*")
    return re.compile(f"^{escaped}$")


def _validate_thresholds(values: Sequence[int]) -> tuple[int, ...]:
    items = list(values)
    if not items:
        raise ValueError("repeat-tool-reminder: `thresholds` must not be empty")
    for value in items:
        if not isinstance(value, int) or isinstance(value, bool) or value < 2:
            raise ValueError(
                f"repeat-tool-reminder: invalid threshold {value!r} — every threshold must be an integer >= 2"
            )
    if len(set(items)) != len(items):
        raise ValueError("repeat-tool-reminder: `thresholds` must not contain duplicates")
    return tuple(sorted(items))


@dataclass
class _Chain:
    key: str
    count: int


class RepeatToolReminder:
    """Per-session tracker for consecutive identical/near-identical tool calls.

    :param thresholds: consecutive-repeat counts triggering reminders
        (default ``(3, 5, 8)``).
    :param include: optional wildcard patterns limiting tracked tools; empty
        tracks all tools except ``exclude``.
    :param exclude: tool names or wildcard patterns transparent to the chain
        (default ``{"todo_write", "team_task_update", "update_goal"}``).
    :param restart_after: tool names or wildcard patterns whose successful
        calls reset the chain without counting (default
        ``{"wait_agent", "job_output", "ask_user_question"}``).
    :param arguments_preview_chars: cap for arguments quoted in detailed reminders.
    """

    def __init__(
        self,
        *,
        thresholds: Sequence[int] = DEFAULT_THRESHOLDS,
        include: Iterable[str] = (),
        exclude: Iterable[str] = DEFAULT_EXCLUDE,
        restart_after: Iterable[str] = DEFAULT_RESTART_AFTER,
        arguments_preview_chars: int = DEFAULT_ARGUMENTS_PREVIEW_CHARS,
    ) -> None:
        self._thresholds = _validate_thresholds(thresholds)
        self._threshold_set = frozenset(self._thresholds)
        if (
            not isinstance(arguments_preview_chars, int)
            or isinstance(arguments_preview_chars, bool)
            or arguments_preview_chars < 1
        ):
            raise ValueError(
                f"repeat-tool-reminder: invalid arguments_preview_chars {arguments_preview_chars!r} — must be an integer >= 1"
            )
        self._arguments_preview_chars = arguments_preview_chars
        self._include_patterns = tuple(_compile_wildcard(p) for p in include)
        self._exclude_patterns = tuple(_compile_wildcard(p) for p in exclude)
        self._restart_patterns = tuple(_compile_wildcard(p) for p in restart_after)
        self._chains: dict[str, _Chain] = {}

    @property
    def thresholds(self) -> tuple[int, ...]:
        """Sorted trigger thresholds."""
        return self._thresholds

    def _matches(self, patterns: tuple[re.Pattern[str], ...], tool_name: str) -> bool:
        return any(pattern.match(tool_name) is not None for pattern in patterns)

    def _is_tracked(self, tool_name: str) -> bool:
        if self._include_patterns and not self._matches(self._include_patterns, tool_name):
            return False
        return not self._matches(self._exclude_patterns, tool_name)

    def observe(
        self,
        session_id: str,
        tool_name: str,
        arguments: Any,
        *,
        is_error: bool = False,
    ) -> UserMessage | None:
        """Record one completed tool call and return a reminder message when triggered.

        :param session_id: session owning this tool call.
        :param tool_name: invoked tool name.
        :param arguments: parsed arguments dict or raw JSON string.
        :param is_error: whether the tool call failed (a failed ``restart_after``
            call does not reset the chain and is counted normally).
        :returns: a :class:`~dsh.contracts.messages.UserMessage` reminder when
            the consecutive count hits a configured threshold, else ``None``.
        """
        if not is_error and self._matches(self._restart_patterns, tool_name):
            self._chains.pop(session_id, None)
            return None
        if not self._is_tracked(tool_name):
            return None

        canonical = canonicalize_arguments(arguments)
        key = json.dumps([tool_name, canonical], ensure_ascii=False, separators=(",", ":"))
        chain = self._chains.get(session_id)
        count = chain.count + 1 if (chain is not None and chain.key == key) else 1
        self._chains[session_id] = _Chain(key=key, count=count)

        if count not in self._threshold_set:
            return None

        text = (
            GENTLE_REMINDER
            if count == self._thresholds[0]
            else detailed_reminder(tool_name, count, _preview_arguments(canonical, self._arguments_preview_chars))
        )
        # UserSource permits extra metadata while remaining a valid MessageSource member.
        source = UserSource(
            producer="repeat-tool-reminder",
            form="notice",
            summary=f"{tool_name} × {count}",
        )
        return create_user_message([TextBlock(text=text)], source=source)

    def reset(self, session_id: str) -> None:
        """Reset one session's repeat chain (e.g. on human user interjection)."""
        self._chains.pop(session_id, None)

    def clear(self) -> None:
        """Clear repeat chains for all sessions."""
        self._chains.clear()

    def count_for(self, session_id: str) -> int:
        """Return the current consecutive repeat count for ``session_id`` (0 if none)."""
        chain = self._chains.get(session_id)
        return chain.count if chain is not None else 0
