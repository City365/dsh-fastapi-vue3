"""LLM request, streaming, and accounting vocabulary.

1:1 port of the non-message half of ``packages/llm/llm/src/types.ts`` plus the
compacted durable stream records of ``packages/llm/llm/src/assistant-stream.ts``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field

from .messages import ContentBlock, Message


class _Open(BaseModel):
    """Base for merge-extensible payloads: unknown fields are preserved."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)


# ---------------------------------------------------------------------------
# Failure and accounting
# ---------------------------------------------------------------------------


class LlmFailure(_Open):
    """Serializable provider or transport failure facts."""

    message: str
    code: str
    status: int | None = None
    providerRetryAfterMs: int | None = None
    requestId: str | None = None
    offloadImages: int | None = None


class TokenUsage(_Open):
    """Token accounting for one model call.

    Counts are disjoint: ``inputTokens`` is uncached input only.
    """

    inputTokens: int = 0
    outputTokens: int = 0
    totalTokens: int | None = None
    cacheReadTokens: int | None = None
    cacheWriteTokens: int | None = None
    reasoningTokens: int | None = None


class StopFinishReason(_Open):
    """The model produced a complete response."""

    kind: Literal["stop"] = "stop"


class ToolCallsFinishReason(_Open):
    """The model stopped to request tool calls."""

    kind: Literal["tool-calls"] = "tool-calls"


class MaxTokensFinishReason(_Open):
    """Generation hit the output-token ceiling."""

    kind: Literal["max-tokens"] = "max-tokens"


class AbortedFinishReason(_Open):
    """The caller cancelled the stream."""

    kind: Literal["aborted"] = "aborted"
    failure: LlmFailure


class ErrorFinishReason(_Open):
    """The provider or transport failed."""

    kind: Literal["error"] = "error"
    failure: LlmFailure


FinishReason = Annotated[
    Union[
        StopFinishReason,
        ToolCallsFinishReason,
        MaxTokensFinishReason,
        AbortedFinishReason,
        ErrorFinishReason,
    ],
    Field(discriminator="kind"),
]
"""Why a model response stopped."""


# ---------------------------------------------------------------------------
# Tool declarations
# ---------------------------------------------------------------------------


class ToolSchema(_Open):
    """JSON-schema description of a tool, as sent to the model."""

    name: str
    description: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    deferLoading: Literal[True] | None = None


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------


class BlockStartChunk(_Open):
    """A content block started at ``index``."""

    type: Literal["block-start"] = "block-start"
    index: int
    blockType: str


class TextDeltaChunk(_Open):
    """Visible text delta for one block."""

    type: Literal["text-delta"] = "text-delta"
    index: int
    text: str


class ReasoningDeltaChunk(_Open):
    """Reasoning delta for one block."""

    type: Literal["reasoning-delta"] = "reasoning-delta"
    index: int
    text: str


class ToolCallDeltaChunk(_Open):
    """Raw tool-argument delta for one call block."""

    type: Literal["tool-call-delta"] = "tool-call-delta"
    index: int
    id: str
    argumentsDelta: str = ""
    name: str | None = None


class BlockEndChunk(_Open):
    """The assembled block at ``index``."""

    type: Literal["block-end"] = "block-end"
    index: int
    block: ContentBlock


class UsageChunk(_Open):
    """Token accounting for the call, emitted before the terminal finish."""

    type: Literal["usage"] = "usage"
    usage: TokenUsage


class FinishChunk(_Open):
    """Terminal stream chunk carrying the stop reason."""

    type: Literal["finish"] = "finish"
    reason: FinishReason
    replayState: Any = None


StreamChunk = Annotated[
    Union[
        BlockStartChunk,
        TextDeltaChunk,
        ReasoningDeltaChunk,
        ToolCallDeltaChunk,
        BlockEndChunk,
        UsageChunk,
        FinishChunk,
    ],
    Field(discriminator="type"),
]
"""Raw streaming protocol emitted by adapters."""


# ---------------------------------------------------------------------------
# Durable compact stream records (assistant-stream.ts)
# ---------------------------------------------------------------------------


class TextChunksRecord(_Open):
    """A compact run of text deltas sharing one block index."""

    type: Literal["text-chunks"] = "text-chunks"
    time0: int
    index: int
    dt: list[int]
    texts: list[str]


class ReasoningChunksRecord(_Open):
    """A compact run of reasoning deltas sharing one block index."""

    type: Literal["reasoning-chunks"] = "reasoning-chunks"
    time0: int
    index: int
    dt: list[int]
    texts: list[str]


class ToolCallChunksRecord(_Open):
    """A compact run of tool-argument deltas sharing one block index."""

    type: Literal["tool-call-chunks"] = "tool-call-chunks"
    time0: int
    index: int
    id: str
    dt: list[int]
    args: list[str]
    name: str | None = None


class RawChunkRecord(_Open):
    """One raw non-delta chunk (block-start, block-end, usage, finish)."""

    type: Literal["chunk"] = "chunk"
    time: int
    chunk: StreamChunk


AssistantStreamRecord = Annotated[
    Union[TextChunksRecord, ReasoningChunksRecord, ToolCallChunksRecord, RawChunkRecord],
    Field(discriminator="type"),
]
"""Lossless compact records embedded in durable assistant events."""


class TimedStreamChunk(_Open):
    """One expanded stream chunk with its relative timestamp."""

    time: int
    chunk: StreamChunk


# ---------------------------------------------------------------------------
# Model catalogue metadata
# ---------------------------------------------------------------------------


class LlmProviderInfo(_Open):
    """Display metadata for one registered provider route."""

    id: str
    name: str


class LlmModelContext(_Open):
    """Provider-owned context capacity for one exact route."""

    contextWindow: int


class LlmReasoningEffortInfo(_Open):
    """Display metadata for one adapter-owned reasoning effort."""

    id: str
    name: str
    description: str | None = None


class LlmModelReasoningInfo(_Open):
    """Selectable reasoning efforts for one exact route."""

    efforts: list[LlmReasoningEffortInfo] = Field(default_factory=list)
    defaultEffort: str | None = None


class LlmModelInfo(_Open):
    """One adapter-discovered model entry."""

    provider: str
    id: str
    name: str
    description: str | None = None
    inputModalities: list[str] | None = None


class LlmResolvedModelInfo(LlmModelInfo):
    """Exact-route model metadata resolved by its owning adapter."""

    context: LlmModelContext | None = None
    defaultMaxTokens: int | None = None
    reasoning: LlmModelReasoningInfo | None = None
    systemPromptUpdate: str | None = None
    toolUpdate: str | None = None


class LlmCallConfig(_Open):
    """The conversation's call configuration, logged in ``request/header``."""

    provider: str = "deepseek"
    model: str = "deepseek-chat"
    reasoningEffort: str | None = None
    temperature: float | None = None
    maxTokens: int | None = None
    stop: list[str] | None = None


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


class ToolHistoryUpdate(_Open):
    """One developer message's resolved tool additions."""

    messageId: str
    additions: list[ToolSchema] = Field(default_factory=list)


class ToolHistory(_Open):
    """Logged tool declarations and update identities since the last reset."""

    tools: list[ToolSchema] = Field(default_factory=list)
    updates: list[ToolHistoryUpdate] = Field(default_factory=list)


class RequestUserInput(_Open):
    """User input for one LLM request without durable Session identity."""

    role: Literal["user"] = "user"
    content: list[ContentBlock] = Field(default_factory=list)


class GenerateOptions(_Open):
    """A single model request, fully assembled."""

    provider: str
    model: str
    messages: list[Any] = Field(default_factory=list)
    reasoningEffort: str | None = None
    system: str | None = None
    tools: list[ToolSchema] | None = None
    toolHistory: ToolHistory | None = None
    temperature: float | None = None
    maxTokens: int | None = None
    stop: list[str] | None = None
    sessionId: str | None = None
    purpose: str | None = None
    signal: Any = None
    """Caller cancellation, forwarded to the adapter as an ``asyncio.Event``."""


__all__ = [
    "AssistantStreamRecord",
    "BlockEndChunk",
    "BlockStartChunk",
    "FinishChunk",
    "FinishReason",
    "GenerateOptions",
    "LlmCallConfig",
    "LlmFailure",
    "LlmModelInfo",
    "LlmProviderInfo",
    "LlmResolvedModelInfo",
    "Message",
    "RawChunkRecord",
    "ReasoningChunksRecord",
    "ReasoningDeltaChunk",
    "StopFinishReason",
    "StreamChunk",
    "TextChunksRecord",
    "TextDeltaChunk",
    "TimedStreamChunk",
    "TokenUsage",
    "ToolCallChunksRecord",
    "ToolCallDeltaChunk",
    "ToolHistory",
    "ToolSchema",
    "UsageChunk",
]
