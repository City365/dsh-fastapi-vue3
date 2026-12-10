"""MCP connector configuration and JSON-RPC 2.0 client (1:1 port of ``packages/mcp``)."""

from .client import (
    MAX_PUBLIC_NAME_LENGTH,
    McpBridgedTool,
    McpManager,
    McpServerConfig,
    McpToolInfo,
    public_tool_name,
)

__all__ = [
    "MAX_PUBLIC_NAME_LENGTH",
    "McpBridgedTool",
    "McpManager",
    "McpServerConfig",
    "McpToolInfo",
    "public_tool_name",
]
