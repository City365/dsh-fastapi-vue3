"""Tool layer: registry, execution pipeline, and the model-facing tools.

The aggregate :data:`TOOLS` list is what a composition registers by default:
``bash``, ``read``, ``write``, ``edit``, ``glob``, ``grep``, ``todo_write``,
``web_search``, ``web_fetch``.
"""

from __future__ import annotations

from typing import Any

from ..contracts.tools import ToolDefinition
from .bash import BashTool
from .errors import FsError, ToolArgsError
from .fs import EditTool, GlobTool, GrepTool, ReadTool, WriteTool
from .pipeline import ToolPipeline, aborted_result, failure_result
from .registry import ToolRegistry, build_registry
from .schema import validate_json_schema
from .todo import TodoWriteTool
from .web import WebFetchTool, WebSearchTool

__all__ = [
    "BashTool",
    "EditTool",
    "FsError",
    "GlobTool",
    "GrepTool",
    "ReadTool",
    "TOOLS",
    "TodoWriteTool",
    "ToolArgsError",
    "ToolPipeline",
    "ToolRegistry",
    "WebFetchTool",
    "WebSearchTool",
    "WriteTool",
    "aborted_result",
    "build_registry",
    "create_tools",
    "default_registry",
    "failure_result",
    "validate_json_schema",
]

TOOLS: list[ToolDefinition] = [
    BashTool(),
    ReadTool(),
    WriteTool(),
    EditTool(),
    GlobTool(),
    GrepTool(),
    TodoWriteTool(),
    WebSearchTool(),
    WebFetchTool(),
]
"""Every default tool, in registration order."""


def create_tools(**options: Any) -> list[ToolDefinition]:
    """Build a fresh default tool list.

    :param options: ``bash``, ``todo``, and ``web`` sub-mappings applied to the
        corresponding tool constructors, e.g. ``bash={"shell": "cmd"}``.
    :returns: every default tool in registration order.
    """
    bash_options = options.get("bash") or {}
    todo_options = options.get("todo") or {}
    web_options = options.get("web") or {}
    return [
        BashTool(**bash_options),
        ReadTool(),
        WriteTool(),
        EditTool(),
        GlobTool(),
        GrepTool(),
        TodoWriteTool(**todo_options),
        WebSearchTool(provider=web_options.get("search_provider")),
        WebFetchTool(provider=web_options.get("fetch_provider")),
    ]


def default_registry(**options: Any) -> ToolRegistry:
    """Build a registry holding every default tool.

    :param options: forwarded to :func:`create_tools`.
    :returns: the populated registry.
    """
    return build_registry(create_tools(**options))
