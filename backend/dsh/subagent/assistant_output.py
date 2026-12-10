"""Canonical selection of a child subagent's final assistant output.

1:1 port of DeepSeek Harness 0.2.2-rc.5 ``packages/subagent/subagent/src/assistant-output.ts``:
selects the last non-empty ``assistant/message`` from child-owned events; only falls
back to accumulated streamed text when no non-empty assistant message exists.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from dsh.contracts.messages import ContentBlock, TextBlock, extract_text_content

__all__ = [
    "AssistantOutputFold",
    "child_owned_events",
    "final_assistant_output",
    "final_assistant_text",
]


def _stream_text(records: Any) -> str:
    """Extract concatenated visible text deltas from compact stream records."""
    if not isinstance(records, Sequence):
        return ""
    parts: list[str] = []
    for rec in records:
        rec_type = rec.get("type") if isinstance(rec, dict) else getattr(rec, "type", None)
        if rec_type == "text":
            chunks = rec.get("chunks") if isinstance(rec, dict) else getattr(rec, "chunks", None)
            if isinstance(chunks, Sequence):
                for item in chunks:
                    if isinstance(item, str):
                        parts.append(item)
        elif rec_type == "chunk":
            chunk = rec.get("chunk") if isinstance(rec, dict) else getattr(rec, "chunk", None)
            c_type = chunk.get("type") if isinstance(chunk, dict) else getattr(chunk, "type", None)
            if c_type == "text-delta":
                text = chunk.get("text") if isinstance(chunk, dict) else getattr(chunk, "text", None)
                if isinstance(text, str):
                    parts.append(text)
    return "".join(parts)


def child_owned_events(events: Sequence[Any]) -> list[Any]:
    """Return the child-owned suffix after the last ``session/end-seed`` boundary."""
    last_seed_idx = -1
    for idx, ev in enumerate(events):
        ev_type = ev.get("type") if isinstance(ev, dict) else getattr(ev, "type", None)
        if ev_type == "session/end-seed":
            last_seed_idx = idx
    return list(events[last_seed_idx + 1 :]) if last_seed_idx >= 0 else list(events)


class AssistantOutputFold:
    """Incremental fold selecting the last non-empty assistant message (or streamed fallback)."""

    def __init__(self) -> None:
        self._message: list[ContentBlock] | None = None
        self._partial: list[str] = []

    def push(self, event: Any) -> None:
        """Fold one session event matching 0.2.2-rc.5 ``AssistantOutputFold.push``."""
        ev_type = event.get("type") if isinstance(event, dict) else getattr(event, "type", None)
        data = event.get("data") if isinstance(event, dict) else getattr(event, "data", None)
        if ev_type == "assistant/message" and data is not None:
            msg = data.get("message") if isinstance(data, dict) else getattr(data, "message", None)
            content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
            if isinstance(content, Sequence) and len(content) > 0:
                self._message = list(content)
        if ev_type in ("assistant/message", "assistant/attempt") and data is not None:
            stream = data.get("stream") if isinstance(data, dict) else getattr(data, "stream", None)
            text = _stream_text(stream)
            if text:
                self._partial.append(text)

    def push_text(self, text: str) -> None:
        """Extend the streamed fallback with raw text."""
        if text:
            self._partial.append(text)

    def collect(self) -> list[ContentBlock] | None:
        """Return the last non-empty assistant message, else accumulated streamed text, else ``None``."""
        if self._message is not None:
            return list(self._message)
        joined = "".join(self._partial)
        if joined:
            return [TextBlock(text=joined)]
        return None


def final_assistant_output(events: Sequence[Any]) -> list[ContentBlock] | None:
    """Select the final assistant output from one child-owned event suffix."""
    fold = AssistantOutputFold()
    for event in child_owned_events(events):
        fold.push(event)
    return fold.collect()


def final_assistant_text(events: Sequence[Any]) -> str | None:
    """Extract trimmed visible text from :func:`final_assistant_output`."""
    blocks = final_assistant_output(events)
    if not blocks:
        return None
    text = extract_text_content(blocks).strip()
    return text if text else None
