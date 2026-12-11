"""Tool registry: name → definition lookup and model-facing schemas.

1:1 port of ``packages/core/tools/src/registry.ts`` reduced to the single
unscoped registry the port composes (no Agent scopes, no PTC inclusion graph).
"""

from __future__ import annotations

from typing import Callable

from ..contracts.errors import ToolCompositionError
from ..contracts.llm import ToolSchema
from ..contracts.tools import ToolDefinition

__all__ = ["ToolRegistry", "build_registry"]


class ToolRegistry:
    """The set of directly callable tool definitions."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> Callable[[], None]:
        """Add one tool definition.

        :param tool: the definition to register.
        :returns: the disposer removing exactly this registration.
        :raises ToolCompositionError: when the name is already registered.
        """
        name = tool.name
        if not isinstance(name, str) or name == "":
            raise ToolCompositionError("a tool definition must declare a non-empty name")
        if name in self._tools:
            raise ToolCompositionError(f'tool "{name}" is already registered')
        self._tools[name] = tool

        def dispose() -> None:
            if self._tools.get(name) is tool:
                del self._tools[name]

        return dispose

    def resolve(self, name: str) -> ToolDefinition | None:
        """Resolve one tool by name.

        :param name: the called tool name.
        :returns: the definition, or ``None`` when the name is unknown.
        """
        return self._tools.get(name)

    def list(self) -> list[ToolDefinition]:
        """List every registered definition.

        :returns: definitions in registration order.
        """
        return list(self._tools.values())

    def names(self) -> list[str]:
        """List every registered tool name.

        :returns: names in registration order.
        """
        return [tool.name for tool in self.list()]

    def schemas(self) -> list[ToolSchema]:
        """Project every definition into its model-facing schema.

        :returns: schemas in registration order.
        """
        return [tool.to_schema() for tool in self.list()]


def build_registry(tools: list[ToolDefinition]) -> ToolRegistry:
    """Build a registry holding one prepared tool list.

    :param tools: definitions to register in order.
    :returns: the populated registry.
    """
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    return registry
