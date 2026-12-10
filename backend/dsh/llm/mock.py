"""Deterministic offline adapter for keyless smoke tests and GUI wiring.

The script is a pure function of the conversation it receives, so replays and
tests never depend on adapter state: with no ``tool``-role message in the request
it streams one text block plus one ``bash`` tool call and finishes with
``tool-calls``; once a tool result is present it streams a closing text block and
finishes with ``stop``. That makes every offline end-to-end run produce exactly
one ``assistant/message`` + ``tool/call`` + ``tool/result`` pair and then settle.
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

from pydantic import TypeAdapter

from ..contracts.llm import (
    AbortedFinishReason,
    BlockEndChunk,
    BlockStartChunk,
    FinishChunk,
    GenerateOptions,
    LlmFailure,
    LlmModelContext,
    LlmModelInfo,
    LlmResolvedModelInfo,
    StopFinishReason,
    StreamChunk,
    TextDeltaChunk,
    TokenUsage,
    ToolCallDeltaChunk,
    ToolCallsFinishReason,
    UsageChunk,
)
from ..contracts.messages import Message, TextBlock, ToolCallBlock
from .abort import is_aborted, signal_of

__all__ = ["MockAdapter", "MOCK_MODEL_ID", "MOCK_PROVIDER"]

MOCK_PROVIDER = "mock"
"""Provider route this adapter owns."""

MOCK_MODEL_ID = "mock-echo"
"""The single model id :class:`MockAdapter` advertises."""

CALL_ID = "call-mock-1"
"""Stable tool-call identity so repeated runs produce identical transcripts."""

_MESSAGE: TypeAdapter[Message] = TypeAdapter(Message)

OPENING = (
    "Mock assistant reply. ",
    "No DEEPSEEK_API_KEY is configured, ",
    "so this response is produced offline.",
)
CLOSING = (
    "Mock tool result received. ",
    "The offline script has nothing else to do.",
)
TOOL_NAME = "bash"
TOOL_ARGUMENTS = '{"command":"echo mock","description":"Run a mock command"}'


class MockAdapter:
    """Offline adapter that exercises the whole loop without a credential."""

    provider = MOCK_PROVIDER
    name = "Mock"

    def __init__(self, *, model: str = MOCK_MODEL_ID, delay_ms: int = 0, provider: str = MOCK_PROVIDER) -> None:
        """Build one adapter.

        :param model: model id advertised and accepted by this route.
        :param delay_ms: pause between chunks, for typewriter-style front ends.
        :param provider: route id when a deployment mounts it under another name.
        """
        self._model = model
        self._delay = max(delay_ms, 0) / 1000
        self._provider = provider
        if provider != MOCK_PROVIDER:
            self.provider = provider

    def provider_info(self, provider: str) -> dict[str, Any]:
        """Describe this adapter's route.

        :param provider: the registered route id.
        :returns: detached display metadata.
        """
        return {"id": provider, "name": self.name}

    def list_models(self) -> list[LlmModelInfo]:
        """List the single offline model.

        :returns: the one mock model entry.
        """
        return [
            LlmModelInfo(
                provider=self.provider,
                id=self._model,
                name="Mock Echo (offline)",
                description="Deterministic offline adapter: one text block plus one tool call.",
                inputModalities=["text"],
            )
        ]

    def resolve_model(self, provider: str, model: str) -> LlmResolvedModelInfo:
        """Resolve the mock route's metadata.

        :param provider: the registered route id.
        :param model: exact model id.
        :returns: identity plus a synthetic context window.
        """
        return LlmResolvedModelInfo(
            provider=provider,
            id=model,
            name="Mock Echo (offline)",
            inputModalities=["text"],
            context=LlmModelContext(contextWindow=200_000),
            defaultMaxTokens=8_192,
        )

    def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        """Stream the offline script for one request.

        :param options: the fully assembled request.
        :returns: the chunk stream, ending in a terminal ``finish`` chunk.
        """
        return self._generate(options)

    def _has_tool_result(self, options: GenerateOptions) -> bool:
        """Whether the conversation already carries a tool result.

        :param options: the fully assembled request.
        :returns: ``True`` once any tool-role message is present.
        """
        for candidate in options.messages or []:
            message = candidate if not isinstance(candidate, dict) else _MESSAGE.validate_python(candidate)
            if getattr(message, "role", None) == "tool":
                return True
        return False

    async def _generate(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        """Emit the deterministic script, honoring cancellation between chunks.

        :param options: the fully assembled request.
        :returns: the chunk stream.
        """
        signal = signal_of(options)
        for chunk in self._script(options):
            if is_aborted(signal):
                yield FinishChunk(
                    reason=AbortedFinishReason(failure=LlmFailure(message="request aborted", code="ABORTED"))
                )
                return
            if self._delay:
                await asyncio.sleep(self._delay)
            yield chunk

    def _script(self, options: GenerateOptions) -> list[StreamChunk]:
        """Build the complete deterministic chunk list for one request.

        :param options: the fully assembled request.
        :returns: every chunk this request produces, in stream order.
        """
        input_tokens = len(options.messages or [])
        if self._has_tool_result(options):
            return [
                BlockStartChunk(index=0, blockType="text"),
                *(TextDeltaChunk(index=0, text=fragment) for fragment in CLOSING),
                BlockEndChunk(index=0, block=TextBlock(text="".join(CLOSING))),
                UsageChunk(usage=TokenUsage(inputTokens=input_tokens, outputTokens=len(CLOSING))),
                FinishChunk(reason=StopFinishReason()),
            ]
        tool_name = TOOL_NAME
        tool_arguments = TOOL_ARGUMENTS
        if options.tools:
            offered = {
                str(entry.get("name") if isinstance(entry, dict) else getattr(entry, "name", ""))
                for entry in options.tools
            }
            if TOOL_NAME not in offered and "pwsh" in offered:
                tool_name = "pwsh"
                tool_arguments = '{"command":"echo mock"}'
        return [
            BlockStartChunk(index=0, blockType="text"),
            *(TextDeltaChunk(index=0, text=fragment) for fragment in OPENING),
            BlockEndChunk(index=0, block=TextBlock(text="".join(OPENING))),
            BlockStartChunk(index=1, blockType="tool-call"),
            ToolCallDeltaChunk(index=1, id=CALL_ID, name=tool_name, argumentsDelta=""),
            ToolCallDeltaChunk(index=1, id=CALL_ID, name=tool_name, argumentsDelta=tool_arguments),
            BlockEndChunk(index=1, block=ToolCallBlock(id=CALL_ID, name=tool_name, arguments=tool_arguments)),
            UsageChunk(usage=TokenUsage(inputTokens=input_tokens, outputTokens=len(OPENING))),
            FinishChunk(reason=ToolCallsFinishReason()),
        ]
