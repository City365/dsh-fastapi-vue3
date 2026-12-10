"""Dynamic prompt context producers: agent instructions, time, and working directory.

Counterpart of ``packages/context/agent-instructions`` and
``packages/context/time-context``.
"""

from __future__ import annotations

from .agent_instructions import (
    DEFAULT_MAX_BYTES,
    INSTRUCTION_FILE_CANDIDATES,
    LOCAL_INSTRUCTION_FILE_CANDIDATES,
    LoadedInstructionFile,
    RenderedAgentInstructions,
    TruncatedInstruction,
    ancestor_chain,
    find_project_root,
    load_agent_instruction_set,
    load_agent_instructions,
)
from .time_context import (
    build_time_context,
    build_working_directory_context,
    format_duration,
    format_timestamp,
)

__all__ = [
    "DEFAULT_MAX_BYTES",
    "INSTRUCTION_FILE_CANDIDATES",
    "LOCAL_INSTRUCTION_FILE_CANDIDATES",
    "LoadedInstructionFile",
    "RenderedAgentInstructions",
    "TruncatedInstruction",
    "ancestor_chain",
    "build_time_context",
    "build_working_directory_context",
    "find_project_root",
    "format_duration",
    "format_timestamp",
    "load_agent_instruction_set",
    "load_agent_instructions",
]
