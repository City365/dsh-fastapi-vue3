"""Ordered system-prompt assembly: identity, environment, and tool list.

Port of the section-ordering half of
``packages/core/system-prompt/src/index.ts``. Assembly is deliberately plain:
sections carry an explicit ``order`` and a unique ``name``, assembly sorts by
``(order, name)``, renders each text, and joins the non-empty results with a
blank line. The same inputs therefore always produce the same text, which is
what lets :meth:`SystemPromptAssembler.system_update` write ``system/message``
only when the rendered prompt actually changed.

Example:
    >>> assembler = SystemPromptAssembler(cwd="D:/work")
    >>> assembler.assemble(tools=[]).splitlines()[0]
    'You are a coding agent running in the DeepSeek Harness Python backend.'

Deviation:
    * No registry, waterfall, ``{{variable}}`` interpolation, scoped overrides,
      retirement notices, or complete-section replacement: the port composes a
      fixed built-in section list plus caller-supplied sections.
    * Runtime context snapshots (``renderContextSections``) are not produced;
      dynamic facts live in the environment section, whose text changes make
      the next assembly differ and so trigger a fresh ``system/message``.
    * Tool order is lexicographic, not the configured ``toolOrder``.
"""

from __future__ import annotations

import platform
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field

from dsh.contracts.llm import ToolSchema
from dsh.contracts.messages import SystemMessage, create_system_message
from dsh.core.session import Session

__all__ = [
    "SECTION_ORDERS",
    "PromptSection",
    "SystemPromptAssembler",
    "render_prompt",
]

SECTION_ORDERS = {
    "harness:identity": -1000,
    "deployment:environment": 100,
    "deployment:tools": 1000,
}
"""Canonical positions of the built-in sections."""

_IDENTITY_TEXT = (
    "You are a coding agent running in the DeepSeek Harness Python backend. "
    "Work through tools, keep responses short, and state assumptions instead of guessing."
)


@dataclass(frozen=True)
class PromptSection:
    """One contributed section of the system prompt.

    :param name: unique logical source name.
    :param order: ascending sort position; equal orders sort by name.
    :param text: section text; trimmed, and dropped when empty.
    """

    name: str
    order: int
    text: str


@dataclass
class SystemPromptAssembler:
    """Compose the ordered system prompt for one deployment.

    :param cwd: working directory reported in the environment section.
    :param sections: extra sections merged with the built-in ones; a section
        whose name matches a built-in replaces it.
    :param include_environment: whether to emit the environment section.
    """

    cwd: str | None = None
    sections: Sequence[PromptSection] = ()
    include_environment: bool = True
    include_agent_instructions: bool = False
    _builtin: list[PromptSection] = field(default_factory=list, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._builtin = [PromptSection("harness:identity", SECTION_ORDERS["harness:identity"], _IDENTITY_TEXT)]
        if self.include_environment:
            self._builtin.append(
                PromptSection(
                    "deployment:environment",
                    SECTION_ORDERS["deployment:environment"],
                    self._environment_text(self.cwd),
                )
            )

    def _environment_text(self, cwd: str | None = None) -> str:
        """Render the environment section from process and session facts.

        :param cwd: optional session working directory override.
        :returns: the environment paragraph.
        """
        effective_cwd = cwd if cwd is not None else self.cwd
        lines = [
            "Environment:",
            f"- Working directory: {effective_cwd or '(unset)'}",
            f"- Platform: {platform.system() or sys.platform}",
            f"- Python: {platform.python_version()}",
        ]
        return "\n".join(lines)

    def assemble(self, *, tools: Sequence[ToolSchema] = (), cwd: str | None = None) -> str:
        """Render the complete system prompt.

        :param tools: model-facing tool declarations to describe.
        :param cwd: optional per-session working directory override.
        :returns: the rendered prompt; ``""`` when every section is empty.
        """
        sections = self._merged_sections(tools, cwd=cwd)
        return render_prompt(sections)

    def _merged_sections(self, tools: Sequence[ToolSchema], *, cwd: str | None = None) -> list[PromptSection]:
        """Merge built-in, tool-list, workspace instructions, and caller sections into sort order.

        :param tools: model-facing tool declarations.
        :param cwd: optional per-session working directory override.
        :returns: sections sorted by ``(order, name)``.
        """
        by_name: dict[str, PromptSection] = {section.name: section for section in self._builtin}
        effective_cwd = cwd if cwd is not None else self.cwd
        if self.include_environment and cwd is not None and cwd != self.cwd:
            by_name["deployment:environment"] = PromptSection(
                "deployment:environment",
                SECTION_ORDERS["deployment:environment"],
                self._environment_text(effective_cwd),
            )
        if self.include_agent_instructions and effective_cwd:
            try:
                from dsh.context.agent_instructions import load_agent_instructions

                rendered = load_agent_instructions(effective_cwd)
                if rendered.text:
                    by_name["context:agent-instructions"] = PromptSection(
                        "context:agent-instructions", 500, rendered.text
                    )
            except Exception:  # noqa: BLE001 - unreadable workspace docs never block prompt assembly
                pass
        tool_text = _tool_list_text(tools)
        if tool_text:
            by_name["deployment:tools"] = PromptSection(
                "deployment:tools", SECTION_ORDERS["deployment:tools"], tool_text
            )
        for section in self.sections:
            by_name[section.name] = section
        return sorted(by_name.values(), key=lambda section: (section.order, section.name))

    def system_update(self, session: Session, text: str) -> SystemMessage | None:
        """Build the ``system/message`` payload an assembly still owes.

        The rendered text is compared with the latest system prompt committed on
        the surface, so an unchanged assembly writes nothing and a mid-session
        update only appends once per distinct prompt.

        :param session: session whose committed system prompt is compared.
        :param text: the assembly's rendered prompt.
        :returns: the message to append, or ``None`` when nothing changed.
        """
        latest = getattr(session, "latest_system_text", None)
        committed = latest() if callable(latest) else session.head_system_text()
        if committed == text:
            return None
        return create_system_message(text)


def render_prompt(sections: Sequence[PromptSection]) -> str:
    """Join rendered sections into one prompt.

    :param sections: sections in their final order.
    :returns: non-empty trimmed texts joined by a blank line.
    """
    rendered = [section.text.strip() for section in sections]
    return "\n\n".join(text for text in rendered if text)


def _tool_list_text(tools: Sequence[ToolSchema]) -> str:
    """Render the tool-list section.

    :param tools: model-facing tool declarations.
    :returns: the tool list, or ``""`` when no tools are declared.
    """
    if not tools:
        return ""
    lines = ["Available tools:"]
    for tool in sorted(tools, key=lambda item: item.name):
        description = tool.description.strip().splitlines()[0] if tool.description.strip() else ""
        lines.append(f"- {tool.name}: {description}" if description else f"- {tool.name}")
    return "\n".join(lines)
