"""WHATWG Server-Sent Events (SSE) framer matching ``eventsource-parser``.

Mirrors ``packages/llm/llm-deepseek/src/sse.ts``:
- Accumulates multiple ``data:`` lines within one event and joins them with
  ``"\\n"`` before dispatching on the terminating blank line.
- Strips at most one leading ASCII space after the field separator ``:``.
- Ignores comment lines starting with ``:``.
- Never dispatches an unterminated trailing event at EOF without a blank line.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["SseEvent", "SseParser"]


@dataclass(frozen=True)
class SseEvent:
    """One complete SSE event dispatched on a blank-line boundary."""

    data: str
    event: str | None = None


class SseParser:
    """Incremental line-fed WHATWG SSE event framer."""

    def __init__(self) -> None:
        self._event: str | None = None
        self._data_lines: list[str] = []

    def feed_line(self, line: str) -> SseEvent | None:
        """Feed one decoded line (with line ending stripped) and return an event if complete.

        :param line: one line from ``response.aiter_lines()``.
        :returns: a complete :class:`SseEvent` on a blank line when at least one
            ``data`` field was collected, else ``None``.
        """
        if line == "":
            if not self._data_lines:
                self._event = None
                return None
            dispatched = SseEvent(data="\n".join(self._data_lines), event=self._event)
            self._event = None
            self._data_lines = []
            return dispatched

        if line.startswith(":"):
            return None

        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]

        if field == "data":
            self._data_lines.append(value)
        elif field == "event":
            self._event = value
        return None
