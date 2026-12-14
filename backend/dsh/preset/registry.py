"""Agent preset registry with official DSH built-in execution mode presets.

1:1 port of ``deepseek-harness/packages/preset``: ships the four official DSH
execution modes (``standard`` 标准模式, ``ptc`` PTC 模式, ``minimal`` 极简模式,
and ``cordis`` 创造模式), supports registering custom presets with disposer
handles, and projects presets for ``/api/catalog`` (``agents``) and
``/api/presets``.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from dsh.contracts import HarnessError

__all__ = [
    "AgentPreset",
    "BUILTIN_PRESETS",
    "PresetRegistry",
]


@dataclass(frozen=True)
class AgentPreset:
    """Declarative configuration for one selectable Agent execution mode preset."""

    id: str
    name: str
    description: str
    systemPrompt: str
    readOnly: bool = False
    allowedTools: tuple[str, ...] | None = None
    builtin: bool = True
    completePrompt: bool = False
    includeRuntimeContext: bool = True
    includeAgentInstructions: bool = True
    allowMcpTools: bool = True
    allowSkills: bool = True
    persistentShell: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to camelCase JSON suitable for ``/api/presets`` and ``/api/catalog``."""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "systemPrompt": self.systemPrompt,
            "readOnly": self.readOnly,
            "allowedTools": list(self.allowedTools) if self.allowedTools is not None else None,
            "builtin": self.builtin,
            "completePrompt": self.completePrompt,
            "includeRuntimeContext": self.includeRuntimeContext,
            "includeAgentInstructions": self.includeAgentInstructions,
            "allowMcpTools": self.allowMcpTools,
            "allowSkills": self.allowSkills,
            "persistentShell": self.persistentShell,
        }


BUILTIN_PRESETS: tuple[AgentPreset, ...] = (
    AgentPreset(
        id="standard",
        name="标准模式",
        description="处理代码、文件和资料，适合大多数任务。Agent 会按需使用检索、编辑和终端等工具。",
        systemPrompt=(
            "You are DeepSeek Harness running in Standard mode. Use filesystem, search, "
            "editing, web, and terminal tools as needed to complete tasks accurately and verify your work."
        ),
        readOnly=False,
        allowedTools=None,
        builtin=True,
    ),
    AgentPreset(
        id="ptc",
        name="PTC 模式",
        description="包含标准模式的所有能力，更适合批量调用工具，并对结果进行筛选、整理、去重、统计或汇总的任务。",
        systemPrompt=(
            "You are DeepSeek Harness running in Programmatic Tool Calling (PTC) mode. "
            "Only run_code is directly callable. Use await tools.name(args) and inspect(value). Only inspect output enters context. Prefer filtering, aggregation, "
            "deduplication, and summarization over large result sets."
        ),
        readOnly=False,
        allowedTools=None,
        builtin=True,
    ),
    AgentPreset(
        id="minimal",
        name="极简模式",
        description="Agent 使用终端和图片读取工具，并支持上下文压缩，适合测试和对比其基础表现。",
        systemPrompt="You are a helpful software engineer assistant.",
        readOnly=False,
        allowedTools=("pwsh" if sys.platform == "win32" else "bash", "read_image"),
        builtin=True,
        completePrompt=True,
        includeRuntimeContext=False,
        includeAgentInstructions=False,
        allowMcpTools=False,
        allowSkills=False,
        persistentShell=True,
    ),
    AgentPreset(
        id="cordis",
        name="创造模式",
        description="用对话定制 DSH：让 Agent 编写插件，添加新功能或界面；也能组合工具和提示词，创建自己的模式。",
        systemPrompt=(
            "You are DeepSeek Harness running in Create (Cordis) mode. Help the user author "
            "plugins, extend capabilities or UI, and compose tools and prompts into custom agent presets."
        ),
        readOnly=False,
        allowedTools=None,
        builtin=True,
    ),
)


class PresetRegistry:
    """Stores built-in and custom agent presets."""

    def __init__(self, *, include_builtins: bool = True) -> None:
        self._presets: dict[str, AgentPreset] = {}
        if include_builtins:
            for preset in BUILTIN_PRESETS:
                self._presets[preset.id] = preset

    def list(self) -> list[AgentPreset]:
        """Return all registered presets preserving registration order."""
        return list(self._presets.values())

    def get(self, preset_id: str) -> AgentPreset:
        """Return one preset by id or raise ``PRESET_NOT_FOUND``."""
        preset = self._presets.get(preset_id)
        if preset is None:
            raise HarnessError(f'preset "{preset_id}" not found', "PRESET_NOT_FOUND")
        return preset

    def register(self, preset: AgentPreset) -> Callable[[], None]:
        """Register or override a preset and return an unregister disposer."""
        if not preset.id or not preset.id.strip():
            raise HarnessError("preset id must be non-empty", "INVALID_REQUEST")
        previous = self._presets.get(preset.id)
        self._presets[preset.id] = preset

        def _dispose() -> None:
            if self._presets.get(preset.id) is preset:
                if previous is not None:
                    self._presets[preset.id] = previous
                else:
                    self._presets.pop(preset.id, None)

        return _dispose

    def to_catalog_agents(self) -> list[dict[str, Any]]:
        """Project registered presets into ``/api/catalog`` ``agents`` entries."""
        return [preset.to_dict() for preset in self._presets.values()]
