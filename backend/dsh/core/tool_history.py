"""Stateful reconstruction of historical tool definitions for request projection.

1:1 port of DeepSeek Harness 0.2.2-rc.5 ``packages/core/session/src/tool-history.ts``:
folds committed ``request/header`` and ``developer/message`` events into a
:class:`~dsh.contracts.llm.ToolHistory` snapshot ``{tools, updates}``.
"""

from __future__ import annotations

import json
from typing import Any

from dsh.contracts.llm import ToolHistory, ToolHistoryUpdate, ToolSchema

__all__ = ["ToolHistoryProjection"]


def _coerce_tool_schema(raw: Any) -> ToolSchema:
    if isinstance(raw, ToolSchema):
        return raw
    if isinstance(raw, dict):
        return ToolSchema.model_validate(raw)
    return ToolSchema.model_validate(raw.model_dump(mode="json", by_alias=True, exclude_none=True))


def _canonical_json(tool: ToolSchema) -> str:
    return json.dumps(
        tool.model_dump(mode="json", by_alias=True, exclude_none=True),
        sort_keys=True,
        separators=(",", ":"),
    )


class ToolHistoryProjection:
    """Folds committed headers and developer messages independently of model capability."""

    def __init__(self) -> None:
        self._headers: dict[int, list[ToolSchema]] = {}
        self._declared: dict[str, ToolSchema] = {}
        self._active: list[ToolSchema] = []
        self._available: set[str] = set()
        self._baseline_seq: int | None = None
        self._history: ToolHistory = ToolHistory(tools=[], updates=[])

    def apply(self, event: Any) -> None:
        """Consume the next committed event in log order."""
        event_type = getattr(event, "type", None)
        if event_type == "request/header":
            data = getattr(event, "data", None)
            header = getattr(data, "header", None)
            raw_tools = getattr(header, "tools", None) or []
            tools = [_coerce_tool_schema(item) for item in raw_tools]
            seq = int(getattr(event, "seq", 0))
            self._headers[seq] = tools
            redeclared = any(
                (before := self._declared.get(tool.name)) is not None
                and _canonical_json(before) != _canonical_json(tool)
                for tool in tools
            )
            reason = getattr(data, "reason", None)
            starts_series = bool(getattr(data, "startsSeries", False))
            if self._baseline_seq is None or reason == "series" or starts_series or redeclared:
                self._baseline_seq = seq
                self._declared = {tool.name: tool for tool in tools}
                self._history = ToolHistory(tools=list(tools), updates=[])
                self._available = {tool.name for tool in tools}
            self._active = tools
        elif event_type == "developer/message":
            data = getattr(event, "data", None)
            message = getattr(data, "message", None)
            if message is None:
                return
            header_seq = getattr(data, "headerSeq", None)
            definitions = self._headers.get(int(header_seq), []) if header_seq is not None else []
            by_name = {tool.name: tool for tool in definitions}
            additions: list[ToolSchema] = []
            content = getattr(message, "content", None) or []
            for block in content:
                block_type = getattr(block, "type", None)
                if block_type == "tool-addition":
                    tool_name = getattr(block, "toolName", None)
                    tool = by_name.get(tool_name) if isinstance(tool_name, str) else None
                    if tool is None:
                        raise ValueError(f"tool history: missing definition for {tool_name}")
                    additions.append(tool)
            for tool in additions:
                self._declared[tool.name] = tool
            for block in content:
                block_type = getattr(block, "type", None)
                tool_name = getattr(block, "toolName", None)
                if not isinstance(tool_name, str):
                    continue
                if block_type == "tool-addition":
                    self._available.add(tool_name)
                elif block_type == "tool-removal":
                    self._available.discard(tool_name)
            msg_id = str(getattr(message, "id", ""))
            self._history = ToolHistory(
                tools=list(self._history.tools),
                updates=[
                    *self._history.updates,
                    ToolHistoryUpdate(messageId=msg_id, additions=additions),
                ],
            )

    def snapshot(self) -> ToolHistory:
        """Read a detached snapshot matching 0.2.2-rc.5 ``ToolHistoryProjection.snapshot()``."""
        if len(self._active) != len(self._available) or any(
            tool.name not in self._available for tool in self._active
        ):
            return ToolHistory(tools=list(self._active), updates=[])
        return ToolHistory(
            tools=list(self._history.tools),
            updates=list(self._history.updates),
        )
