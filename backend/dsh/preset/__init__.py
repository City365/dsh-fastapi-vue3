"""Agent presets package (1:1 port of ``packages/preset``)."""

from .registry import AgentPreset, BUILTIN_PRESETS, PresetRegistry

__all__ = [
    "AgentPreset",
    "BUILTIN_PRESETS",
    "PresetRegistry",
]
