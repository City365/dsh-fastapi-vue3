"""Provider-neutral message and content-block vocabulary.

1:1 port of ``packages/llm/llm/src/message.ts`` and the content-block section of
``packages/llm/llm/src/types.ts``, plus the attachment references from
``packages/attachment/attachment/src/types.ts``.

The maps in the TypeScript source are merge-extensible; the Python port models
that with ``extra="allow"`` on every payload so an unknown field survives a
persistence round trip instead of being dropped.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field

from .brand import MessageId, ToolCallId, message_id

CONTEXT_SUMMARY_MAX_CHARS = 120
"""Bound for a ``notice`` context summary."""


class _Open(BaseModel):
    """Base for merge-extensible payloads: unknown fields are preserved."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)


class _Frozen(_Open):
    """Base for immutable value objects published into the session log."""

    model_config = ConfigDict(extra="allow", populate_by_name=True, frozen=True)


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


class ImageAttachmentRef(_Open):
    """Durable reference to one immutable normalized image."""

    attachmentId: str
    mediaType: str
    bytes: int
    width: int
    height: int
    name: str | None = None
    originalDimensions: dict[str, int] | None = None


class FileAttachmentRef(_Open):
    """Durable reference to one verbatim stored file."""

    attachmentId: str
    name: str
    bytes: int


# ---------------------------------------------------------------------------
# Content blocks
# ---------------------------------------------------------------------------


class TextBlock(_Open):
    """Plain text visible to the end user."""

    type: Literal["text"] = "text"
    text: str


class ReasoningBlock(_Open):
    """Reasoning content, distinct from visible text."""

    type: Literal["reasoning"] = "reasoning"
    text: str


class ImageBlock(_Open):
    """A durable raster image reference in user or assistant content."""

    type: Literal["image"] = "image"
    attachment: ImageAttachmentRef
    offloaded: Literal[True] | None = None


class FileBlock(_Open):
    """A durable verbatim file reference, valid in user content."""

    type: Literal["file"] = "file"
    attachment: FileAttachmentRef


class ToolCallBlock(_Open):
    """A tool invocation requested by the model."""

    type: Literal["tool-call"] = "tool-call"
    id: str
    name: str
    arguments: str


class ToolAdditionBlock(_Open):
    """Activates a tool definition from a historical request header."""

    type: Literal["tool-addition"] = "tool-addition"
    toolName: str


class ToolRemovalBlock(_Open):
    """Records the dynamic removal of a tool by name."""

    type: Literal["tool-removal"] = "tool-removal"
    toolName: str


ContentBlock = Annotated[
    Union[
        TextBlock,
        ReasoningBlock,
        ImageBlock,
        FileBlock,
        ToolCallBlock,
        ToolAdditionBlock,
        ToolRemovalBlock,
    ],
    Field(discriminator="type"),
]
"""Any known content block; unknown ``type`` values are refused at the boundary."""


# ---------------------------------------------------------------------------
# Message sources
# ---------------------------------------------------------------------------


class _SourceBase(_Open):
    """A message source tag."""


class InstructionSource(_SourceBase):
    kind: Literal["agent-instructions"]
    form: Literal["instructions"] = "instructions"
    changes: list[dict[str, Any]] = Field(default_factory=list)
    baseline: bool | None = None
    baselineIdentity: str | None = None


class ReferenceSource(_SourceBase):
    kind: Literal["session-reference"]
    form: Literal["recall"] = "recall"
    version: int = 1
    references: list[dict[str, Any]]


class GoalSource(_SourceBase):
    kind: Literal["goal"] = "goal"
    goalId: str
    revision: int
    round: int


class UserSource(_SourceBase):
    """Content typed by a human."""

    kind: Literal["user"] = "user"


class ModelSource(_SourceBase):
    """Content produced by a routed model."""

    kind: Literal["model"] = "model"
    provider: str
    model: str
    replayState: Any = None


class ToolSource(_SourceBase):
    """A tool-role message answering one call."""

    kind: Literal["tool"] = "tool"
    callId: str


class SystemPromptSource(_SourceBase):
    """A rendered system prompt attributed to the system-prompt producer."""

    kind: Literal["system-prompt"] = "system-prompt"
    complete: Literal[True] | None = None
    reset: Literal[True] | None = None
    sections: list[dict[str, Any]] | None = None


class CompactCheckpointSource(_SourceBase):
    """A compaction checkpoint standing in for one summarized surface range.

    Port of ``CompactionCheckpointSource`` from
    ``packages/compaction/compaction/src/checkpoint.ts``: the replacement user
    message of a compaction transaction carries this source, so a consumer
    recognizes a checkpoint and correlates it with the durable lifecycle.
    """

    kind: Literal["compact-checkpoint"] = "compact-checkpoint"
    compactionId: str
    sourceCommandId: str | None = None


class AgentMessageSource(_SourceBase):
    """Durable attribution for one model-authored message between Agents.

    1:1 port of ``AgentMessageSource`` from
    ``packages/subagent/subagent/src/continuation-messages.ts``.
    """

    kind: Literal["agent-message"] = "agent-message"
    form: Literal["relay"] = "relay"
    senderSessionId: str


class SubagentSettledMessageSource(_SourceBase):
    """Durable attribution for a continuable child settling notice.

    1:1 port of ``SubagentSettledMessageSource`` from
    ``packages/subagent/subagent/src/continuation-messages.ts``.
    """

    kind: Literal["subagent-settled"] = "subagent-settled"
    form: Literal["notice"] = "notice"
    summary: str
    senderSessionId: str
    stopReason: str | None = None


class ContextSection(_Open):
    """Named contribution committed into a runtime or clock snapshot."""

    name: str
    text: str


class ContextSnapshotSource(_SourceBase):
    """Durable attribution for a runtime or clock snapshot."""

    kind: Literal["runtime-context", "time-context"]
    form: Literal["snapshot"] = "snapshot"
    sections: list[ContextSection] = Field(default_factory=list)


class SkillCatalogSource(_SourceBase):
    """Durable attribution for one published session skill catalog.

    1:1 port of ``SkillCatalogSource`` from ``packages/skill/tool-skill/src/index.ts``.
    """

    kind: Literal["skill-catalog"] = "skill-catalog"
    form: Literal["catalog"] = "catalog"
    update: Literal[True] | None = None
    incomplete: Literal[True] | None = None
    entries: list[dict[str, str]] = Field(default_factory=list)


class SkillInvocationSource(_SourceBase):
    """Durable attribution for a user-explicit ``/<skill>`` instructions injection."""

    kind: Literal["skill-invocation"] = "skill-invocation"
    form: Literal["instructions"] = "instructions"
    name: str


class ProgramSource(_SourceBase):
    kind: Literal["ptc-mode"] = "ptc-mode"


class JobNoticeSource(_SourceBase):
    kind: Literal["tool-jobs"] = "tool-jobs"
    form: Literal["notice"] = "notice"
    summary: str


class ScheduleSource(_SourceBase):
    """Durable attribution for a scheduled reminder delivered to an Agent."""

    kind: Literal["schedule"] = "schedule"
    scheduleId: str | None = None


MessageSource = Annotated[
    Union[
        UserSource,
        GoalSource,
        InstructionSource,
        ReferenceSource,
        ModelSource,
        ToolSource,
        SystemPromptSource,
        CompactCheckpointSource,
        AgentMessageSource,
        SubagentSettledMessageSource,
        ContextSnapshotSource,
        SkillCatalogSource,
        SkillInvocationSource,
        ScheduleSource,
        ProgramSource,
        JobNoticeSource,
    ],
    Field(discriminator="kind"),
]
"""Any known message source."""


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


class _MessageBase(_Frozen):
    """Shared immutable fields of every conversation message."""

    id: str
    content: list[ContentBlock] = Field(default_factory=list)
    source: MessageSource


class SystemMessage(_MessageBase):
    """A rendered system prompt; empty content sends no prompt."""

    role: Literal["system"] = "system"
    source: SystemPromptSource


class DeveloperMessage(_MessageBase):
    """Incremental agent session changes in conversation order."""

    role: Literal["developer"] = "developer"


class UserMessage(_MessageBase):
    """A user-role message on the model-visible surface."""

    role: Literal["user"] = "user"


class AssistantMessage(_MessageBase):
    """A model-produced assistant message."""

    role: Literal["assistant"] = "assistant"
    source: ModelSource


class ToolResultMessage(_MessageBase):
    """A tool-role message carrying the result of one invocation."""

    role: Literal["tool"] = "tool"
    source: ToolSource
    toolCallId: str
    isError: bool | None = None


Message = Annotated[
    Union[
        SystemMessage,
        DeveloperMessage,
        UserMessage,
        AssistantMessage,
        ToolResultMessage,
    ],
    Field(discriminator="role"),
]
"""Any persisted conversation message."""


# ---------------------------------------------------------------------------
# Factories — mirrors the create* helpers in message.ts
# ---------------------------------------------------------------------------


def new_message_id() -> MessageId:
    """Mint a fresh message identity the same way ``randomUUID()`` does.

    :returns: a new :class:`MessageId`.
    """
    return message_id(str(uuid.uuid4()))


def text_block(text: str) -> TextBlock:
    """Build one text block.

    :param text: literal content.
    :returns: a text block.
    """
    return TextBlock(text=text)


def create_system_message(text: str) -> SystemMessage:
    """Create a system message holding a rendered prompt.

    :param text: the complete rendered prompt; ``""`` records "no prompt".
    :returns: an immutable system message with a fresh identity.
    """
    return SystemMessage(
        id=new_message_id(),
        content=[] if text == "" else [TextBlock(text=text)],
        source=SystemPromptSource(),
    )


def create_user_message(content: list[ContentBlock], source: Any = None) -> UserMessage:
    """Create one identified user-role message.

    :param content: exact model-facing blocks.
    :param source: producer source; defaults to :class:`UserSource`.
    :returns: an immutable user message with a fresh identity.
    """
    return UserMessage(id=new_message_id(), content=content, source=source or UserSource())


def create_assistant_message(
    content: list[ContentBlock], provider: str, model: str, replay_state: Any = None
) -> AssistantMessage:
    """Create one identified assistant message.

    :param content: exact model-facing blocks.
    :param provider: provider route that produced the content.
    :param model: provider model id that produced the content.
    :param replay_state: adapter-private replay payload, when the adapter produced one.
    :returns: an immutable assistant message with a fresh identity.
    """
    return AssistantMessage(
        id=new_message_id(),
        content=content,
        source=ModelSource(provider=provider, model=model, replayState=replay_state),
    )


def create_tool_result_message(
    call_id: ToolCallId | str, content: list[ContentBlock], is_error: bool
) -> ToolResultMessage:
    """Create one identified tool-result message.

    :param call_id: call identity this message answers.
    :param content: model-facing result blocks.
    :param is_error: whether the invocation failed.
    :returns: an immutable tool-role message with a fresh identity.
    """
    call = str(call_id)
    return ToolResultMessage(
        id=new_message_id(),
        content=content,
        source=ToolSource(callId=call),
        toolCallId=call,
        isError=is_error,
    )


def extract_text_content(
    content: list[ContentBlock], separator: str = "", trim: bool = False
) -> str:
    """Join only text blocks in content order.

    :param content: source blocks to read in their existing order.
    :param separator: text inserted between text blocks.
    :param trim: trim each text block and omit blocks left empty.
    :returns: joined text, or ``""`` when no text blocks are present.
    """
    texts = [block.text for block in content if isinstance(block, TextBlock)]
    if trim:
        texts = [text.strip() for text in texts if text.strip()]
    return separator.join(texts)


def bound_context_summary(summary: str) -> str:
    """Bound one notice summary to :data:`CONTEXT_SUMMARY_MAX_CHARS`.

    :param summary: the producer's one-line account of any length.
    :returns: the account, ellipsized when it exceeds the bound.
    """
    if len(summary) <= CONTEXT_SUMMARY_MAX_CHARS:
        return summary
    return f"{summary[: CONTEXT_SUMMARY_MAX_CHARS - 1]}…"
