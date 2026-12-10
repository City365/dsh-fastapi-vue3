"""Incremental chunk-to-message assembler.

1:1 port of ``packages/llm/llm/src/assembler.ts``: the single canonical
assembly algorithm that turns a raw chunk stream into content blocks and the
final assistant message. Tolerates delta-only protocols; deltas that arrive for
an index already closed by ``block-end`` are ignored, so a misbehaving adapter
cannot corrupt a completed block.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..contracts.llm import (
    BlockEndChunk,
    BlockStartChunk,
    FinishChunk,
    FinishReason,
    ReasoningDeltaChunk,
    StopFinishReason,
    StreamChunk,
    TextDeltaChunk,
    TokenUsage,
    ToolCallDeltaChunk,
    UsageChunk,
)
from ..contracts.messages import ContentBlock, ReasoningBlock, TextBlock, ToolCallBlock


@dataclass
class _PartialBlock:
    """One block under assembly."""

    blockType: str
    text: str = ""
    toolCallId: str | None = None
    toolCallName: str | None = None
    toolCallArguments: str = ""
    block: ContentBlock | None = None


@dataclass
class BlockAssembler:
    """Assemble raw stream chunks into content blocks and one assistant message."""

    _partials: dict[int, _PartialBlock] = field(default_factory=dict)
    _order: list[int] = field(default_factory=list)
    _usage: TokenUsage | None = None
    _finish: FinishReason | None = None
    _replay_state: Any = None

    def push(self, chunk: StreamChunk) -> None:
        """Feed one chunk into the assembly state.

        :param chunk: the next raw chunk, in stream order.
        """
        if isinstance(chunk, BlockStartChunk):
            if chunk.index not in self._partials:
                self._order.append(chunk.index)
                self._partials[chunk.index] = _PartialBlock(blockType=chunk.blockType)
            return
        if isinstance(chunk, TextDeltaChunk | ReasoningDeltaChunk):
            partial = self._ensure(chunk.index, "text" if isinstance(chunk, TextDeltaChunk) else "reasoning")
            if partial.block is not None:
                return
            partial.text += chunk.text
            return
        if isinstance(chunk, ToolCallDeltaChunk):
            partial = self._ensure(chunk.index, "tool-call")
            if partial.block is not None:
                return
            partial.toolCallId = chunk.id
            if chunk.name:
                partial.toolCallName = chunk.name
            partial.toolCallArguments += chunk.argumentsDelta
            return
        if isinstance(chunk, BlockEndChunk):
            partial = self._ensure(chunk.index, chunk.block.type)
            if partial.block is not None:
                return
            partial.block = chunk.block
            return
        if isinstance(chunk, UsageChunk):
            self._usage = chunk.usage
            return
        if isinstance(chunk, FinishChunk):
            self._finish = chunk.reason
            self._replay_state = chunk.replayState
            return

    def _ensure(self, index: int, block_type: str) -> _PartialBlock:
        """Read or create the partial for one index.

        :param index: block index.
        :param block_type: block type recorded for a new partial.
        :returns: the live partial.
        """
        partial = self._partials.get(index)
        if partial is None:
            partial = _PartialBlock(blockType=block_type)
            self._partials[index] = partial
            self._order.append(index)
        return partial

    def _assemble(self, partial: _PartialBlock, index: int) -> ContentBlock:
        """Project one partial into a content block.

        :param partial: the partial to close.
        :param index: its block index, used for a synthesized call id.
        :returns: the content block.
        :raises ValueError: for an incomplete block of an unknown type.
        """
        if partial.block is not None:
            return partial.block
        if partial.blockType == "text":
            return TextBlock(text=partial.text)
        if partial.blockType == "reasoning":
            return ReasoningBlock(text=partial.text)
        if partial.blockType == "tool-call":
            return ToolCallBlock(
                id=partial.toolCallId or f"call-{index}",
                name=partial.toolCallName or "",
                arguments=partial.toolCallArguments,
            )
        raise ValueError(f'cannot assemble incomplete block of type "{partial.blockType}"')

    def _must_get(self, index: int) -> _PartialBlock:
        """Read the partial for one assembled index.

        :param index: block index known to be in ``order``.
        :returns: the partial.
        :raises RuntimeError: when the assembly invariant is violated.
        """
        partial = self._partials.get(index)
        if partial is None:
            raise RuntimeError(f"BlockAssembler invariant violated: no partial for index {index}")
        return partial

    def blocks(self) -> list[ContentBlock]:
        """Assemble every block seen so far, in stream order.

        Max-token truncation drops tool calls, which cannot be executed safely.

        :returns: one block per seen index.
        """
        assembled = [self._assemble(self._must_get(index), index) for index in self._order]
        if self.finish.kind != "max-tokens":
            return assembled
        return [block for block in assembled if block.type != "tool-call"]

    def interrupted_blocks(self) -> list[ContentBlock]:
        """Assemble the prefix an interrupted stream can safely finalize.

        :returns: closed and open text/reasoning blocks with non-whitespace text.
        """
        kept: list[ContentBlock] = []
        for index in self._order:
            partial = self._must_get(index)
            kind = partial.block.type if partial.block is not None else partial.blockType
            if kind not in ("text", "reasoning"):
                continue
            block = self._assemble(partial, index)
            if block.type in ("text", "reasoning") and block.text.strip() != "":
                kept.append(block)
        return kept

    @property
    def usage(self) -> TokenUsage | None:
        """Usage from the ``usage`` chunk, or ``None`` until one arrives.

        :returns: the accounting record when the adapter emitted one.
        """
        return self._usage

    @property
    def finish(self) -> FinishReason:
        """Finish reason from the ``finish`` chunk.

        :returns: the recorded reason, or ``stop`` when the stream ended without one.
        """
        return self._finish if self._finish is not None else StopFinishReason()

    @property
    def replay_state(self) -> Any:
        """Replay payload from the terminal finish chunk, if any.

        :returns: the adapter-private replay payload, or ``None``.
        """
        return self._replay_state


__all__ = ["BlockAssembler"]
