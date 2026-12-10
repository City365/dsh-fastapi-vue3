"""First-party semantic text extraction for session-query consumers.

1:1 port of DeepSeek Harness 0.2.2-rc.5 ``session-query/src/extraction.ts``.

Indexes strictly:
- ``user/message`` (``text`` and ``tool-call`` blocks; skips ``reasoning``)
- ``assistant/message`` (``text`` and ``tool-call`` blocks; skips ``reasoning``)
- ``tool/call`` (``name``, ``arguments``)
- ``tool/result`` (``message.content`` + ``error.name`` + ``error.code``)
- ``todo/write`` (``status`` + ``content`` for each todo)
- ``turn/end`` (non-``completed`` outcomes: ``error``, ``aborted``, ``max-tokens``, ``interrupted``)

Excludes ``system/message``, ``developer/message``, ``reasoning`` blocks,
structural events, and unknown events — matching 0.2.2-rc.5 verbatim.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

__all__ = ["extract_session_event_text"]


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def extract_session_event_text(event: Any) -> str:
    """Extract searchable semantic text from one first-party session event.

    :param event: typed ``SessionEvent`` model or decoded event dict.
    :returns: newline-joined semantic text, or ``""`` when non-searchable.
    """
    etype = _get(event, "type", "")
    data = _get(event, "data")
    if data is None:
        return ""

    if etype == "user/message":
        return _content_text(_get(data, "content"))
    if etype == "assistant/message":
        msg = _get(data, "message")
        return _content_text(_get(msg, "content")) if msg is not None else ""
    if etype == "tool/call":
        return _join_text([
            str(_get(data, "name", "") or ""),
            str(_get(data, "arguments", "") or ""),
        ])
    if etype == "tool/result":
        msg = _get(data, "message")
        err = _get(data, "error")
        return _join_text([
            _content_text(_get(msg, "content")) if msg is not None else "",
            str(_get(err, "name", "") or "") if err is not None else "",
            str(_get(err, "code", "") or "") if err is not None else "",
        ])
    if etype == "todo/write":
        todos = _get(data, "todos") or ()
        parts: list[str] = []
        if isinstance(todos, Sequence) and not isinstance(todos, (str, bytes)):
            for todo in todos:
                parts.append(str(_get(todo, "status", "") or ""))
                parts.append(str(_get(todo, "content", "") or ""))
        return _join_text(parts)
    if etype == "turn/end":
        return _turn_end_text(_get(data, "reason"))
    # turn/start, step/start, step/end, assistant/attempt, request/header,
    # system/message, developer/message, and unknown events are non-searchable.
    return ""


def _turn_end_text(reason: Any) -> str:
    if reason is None:
        return ""
    kind = str(_get(reason, "kind", "") or "")
    if kind == "error":
        err = _get(reason, "error")
        message = str(_get(err, "message", "") or "") if err is not None else ""
        return _join_text(["error", message])
    if kind == "aborted":
        return "aborted"
    if kind in ("max-tokens", "interrupted"):
        return kind
    if kind == "completed":
        return ""
    return ""


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return _join_text([content])
    if not isinstance(content, Sequence) or isinstance(content, (bytes, bytearray)):
        return ""
    parts: list[str] = []
    for block in content:
        parts.extend(_block_text(block))
    return _join_text(parts)


def _block_text(block: Any) -> list[str]:
    btype = _get(block, "type", "")
    if btype == "text":
        text = _get(block, "text", "")
        return [text] if isinstance(text, str) else []
    if btype == "reasoning":
        return []
    if btype == "tool-call":
        name = _get(block, "name", "")
        arguments = _get(block, "arguments", "")
        return [
            name if isinstance(name, str) else "",
            arguments if isinstance(arguments, str) else "",
        ]
    return []


def _join_text(parts: Sequence[str]) -> str:
    cleaned = [part.strip() for part in parts if isinstance(part, str) and part.strip()]
    return "\n".join(cleaned)
