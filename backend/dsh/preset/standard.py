"""Load the Windows Standard tool composition and scope it to one preset."""

from __future__ import annotations

import sys
import tomllib
from importlib.resources import files

from dsh.contracts import ToolDefinition
from dsh.tools.bash import PwshTool
from dsh.tools.registry import ToolRegistry


class WindowsStandardTools(ToolRegistry):
    """Live view over host tools with Windows Standard additions and exclusions."""

    def __init__(self, host: ToolRegistry, excluded: frozenset[str]) -> None:
        super().__init__()
        self._host = host
        self.excluded = excluded

    def resolve(self, name: str) -> ToolDefinition | None:
        """Resolve a Standard tool from the scope or current host registrations."""
        if name in self.excluded:
            return None
        return super().resolve(name) or self._host.resolve(name)

    def list(self) -> list[ToolDefinition]:
        """Use the original system-prompt default order, including live plugins."""
        tools = {tool.name: tool for tool in self._host.list() if tool.name not in self.excluded}
        tools.update((tool.name, tool) for tool in super().list())
        return sorted(tools.values(), key=lambda tool: tool.name.encode("utf-16-be"))


def load_windows_standard_tools(host: ToolRegistry) -> WindowsStandardTools | None:
    """Load built-in tool plugin settings for Standard on Windows at host startup."""
    if sys.platform != "win32":
        return None
    profile = tomllib.loads(files(__package__).joinpath("windows-standard.toml").read_text(encoding="utf-8"))
    plugins = profile["plugins"]
    excluded = frozenset(
        name
        for name, enabled in (
            ("bash", plugins["tool-bash"]["enabled"]),
            ("pwsh", plugins["tool-pwsh"]["enabled"]),
            ("apply_patch", plugins["tool-fs"]["applyPatch"]),
        )
        if not enabled
    )
    tools = WindowsStandardTools(host, excluded)
    if "pwsh" not in excluded:
        tools.register(PwshTool())
    return tools
