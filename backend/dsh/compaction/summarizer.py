"""One-shot summarization of a compacted conversation prefix.

Port of ``packages/compaction/compaction-basic/src/summarizer.ts``. The call
replays the last routed request's own system prompt, tool declarations, and the
messages being compacted, then appends :data:`COMPACTION_INSTRUCTION` as the
final user message. That makes the auxiliary call a genuine prefix of the
conversation, so the provider's KV cache is reused instead of invalidated.

Example:
    >>> result = await summarize_with_llm(runtime, config, input_, agent, route)  # doctest: +SKIP
    >>> result.summary[0].text.startswith("## Primary Request")  # doctest: +SKIP
    True

Deviation:
    * ``COMPACTION_INSTRUCTION`` and its framing are reproduced verbatim; do not
      translate or restructure them.
    * No ``toolHistory`` is attached to the request: the port's
      ``GenerateOptions.toolHistory`` carries the logged header projection, which
      a compaction replay does not need.
    * ``purpose`` is passed as ``"compaction"``; adapters that ignore it simply
      stream normally.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from dsh.contracts.errors import HarnessError
from dsh.contracts.llm import (
    BlockEndChunk,
    BlockStartChunk,
    FinishChunk,
    GenerateOptions,
    ReasoningDeltaChunk,
    TextDeltaChunk,
    ToolCallDeltaChunk,
    UsageChunk,
)
from dsh.contracts.messages import ReasoningBlock, TextBlock, ToolCallBlock, create_user_message
from dsh.compaction.types import SummaryResult

__all__ = [
    "COMPACTION_INSTRUCTION",
    "SummarizationConfig",
    "SummarizationInput",
    "summarize_with_llm",
]

COMPACTION_INSTRUCTION = "\n".join(
    [
        "You are now acting as a compaction engine for this AI coding assistant. Condense the "
        "conversation ABOVE into a structured checkpoint that lets another model resume the work "
        "with no loss of essential context.",
        "",
        "Output EXACTLY the Markdown structure below: keep every section, in order. Use terse "
        'bullets, not prose paragraphs. Write "(none)" for an empty section — never drop a section.',
        "",
        "## Primary Request and Intent",
        "- [the user's original and evolving goals; quote verbatim where the exact wording matters]",
        "",
        "## Key Technical Concepts",
        "- [technologies, frameworks, patterns, and conventions in play]",
        "",
        "## Files and Code",
        "- [exact path: why it matters, key changes or snippets]",
        "",
        "## Errors and Fixes",
        "- [error: how it was resolved, plus any related user feedback]",
        "",
        "## Pending Jobs",
        "- [explicitly requested work not yet completed]",
        "",
        "## Current Work",
        "- [precisely what was in progress at this checkpoint]",
        "",
        "## Next Step",
        '- [the single next action, directly in line with the most recent request, or "(none)"]',
        "",
        "## Critical Context",
        "- [decisions and their rationale, constraints, user preferences, open questions, data "
        "needed to continue]",
        "",
        "Rules:",
        "- Write concise English engineering prose. Preserve exact file paths, commands, error "
        "strings, identifiers, numeric values, function signatures, and syntax fragments.",
        "- Capture user feedback and explicit instructions faithfully, especially corrections.",
        "- Do NOT mention this summarization request or that the context was compacted.",
        "- Output only the checkpoint text: do not call any tool or take any other action.",
        "- If the conversation already contains a <compacted-summary> block, it is a PRIOR "
        "checkpoint. Do not copy it forward verbatim: preserve still-true facts, drop stale ones, "
        "and merge newer information into a single consolidated summary under the same structure.",
    ]
)
"""The verbatim summarization directive delivered as the final user message."""


@dataclass(frozen=True)
class SummarizationConfig:
    """Summarization route and generation cap resolved for one target.

    :param summarizationProvider: configured summary route provider, or ``""``.
    :param summarizationModel: configured summary route model, or ``""``.
    :param maxTokens: generation cap sent with the summarization request.
    """

    summarizationProvider: str = ""
    summarizationModel: str = ""
    maxTokens: int = 65_536


@dataclass(frozen=True)
class SummarizationInput:
    """The replayed conversation surface the summarizer condenses.

    :param messages: derived system head (when present) followed by the shadowed
        region, in surface order.
    :param tools: the conversation's tool schemas, reused for prefix-cache
        alignment; absent when the request carried none.
    """

    messages: list[Any]
    tools: Sequence[Any] | None = None


class _Assembler:
    """Assemble one text-only stream into content blocks."""

    def __init__(self) -> None:
        self._order: list[int] = []
        self._slots: dict[int, dict[str, Any]] = {}

    def _slot(self, index: int, kind: str) -> dict[str, Any]:
        """Return the mutable slot for one block index.

        :param index: stream block index.
        :param kind: kind recorded on first sight.
        :returns: the slot record.
        """
        slot = self._slots.get(index)
        if slot is None:
            slot = {"kind": kind, "text": "", "id": "", "name": None, "arguments": "", "block": None}
            self._slots[index] = slot
            self._order.append(index)
        return slot

    def push(self, chunk: Any) -> None:
        """Fold one stream chunk into the accumulated blocks.

        :param chunk: raw stream chunk.
        """
        if isinstance(chunk, BlockStartChunk):
            self._slot(chunk.index, chunk.blockType)["kind"] = chunk.blockType
        elif isinstance(chunk, TextDeltaChunk):
            self._slot(chunk.index, "text")["text"] += chunk.text
        elif isinstance(chunk, ReasoningDeltaChunk):
            self._slot(chunk.index, "reasoning")["text"] += chunk.text
        elif isinstance(chunk, ToolCallDeltaChunk):
            slot = self._slot(chunk.index, "tool-call")
            slot["id"] = chunk.id or slot["id"]
            if chunk.name:
                slot["name"] = chunk.name
            slot["arguments"] += chunk.argumentsDelta
        elif isinstance(chunk, BlockEndChunk):
            self._slot(chunk.index, getattr(chunk.block, "type", "text"))["block"] = chunk.block

    def blocks(self) -> list[Any]:
        """Finish the accumulated content.

        :returns: content blocks in first-seen index order.
        """
        blocks: list[Any] = []
        for index in self._order:
            slot = self._slots[index]
            if slot["block"] is not None:
                blocks.append(slot["block"])
            elif slot["kind"] == "text" and slot["text"]:
                blocks.append(TextBlock(text=slot["text"]))
            elif slot["kind"] == "reasoning" and slot["text"]:
                blocks.append(ReasoningBlock(text=slot["text"]))
            elif slot["kind"] == "tool-call":
                blocks.append(
                    ToolCallBlock(id=slot["id"], name=slot["name"] or "", arguments=slot["arguments"])
                )
        return blocks


async def summarize_with_llm(
    runtime: Any,
    config: Any,
    input_: SummarizationInput,
    agent: Any,
    conversation: dict[str, str] | None,
    signal: Any = None,
) -> SummaryResult:
    """Run one cache-reusing summarization call.

    :param runtime: model runtime exposing ``stream(options)``.
    :param config: resolved configuration naming the summary route and cap.
    :param input_: the replayed conversation prefix to condense.
    :param agent: supplies the session id.
    :param conversation: fallback route used when ``config`` names none.
    :param signal: optional cancellation event.
    :returns: safe text-only summary blocks and the exact call envelope.
    :raises RuntimeError: when no route is available or the output is empty.
    :raises HarnessError: when the stream fails, is truncated, or returns images.
    """
    configured_provider = getattr(config, "summarizationProvider", "") or ""
    configured = (
        None
        if configured_provider == ""
        else {
            "provider": configured_provider,
            "model": getattr(config, "summarizationModel", "") or "",
        }
    )
    target = configured or conversation
    if target is None:
        raise RuntimeError(
            "no provider/model available for summarization: set both BasicCompactionConfig "
            "summarization fields, route one request, or set both AgentOptions fields"
        )
    max_tokens = getattr(config, "maxTokens", None)

    messages: list[Any] = [
        *input_.messages,
        create_user_message([TextBlock(text=COMPACTION_INSTRUCTION)]),
    ]
    session = getattr(agent, "session", None)
    tool_history = None
    if session is not None and callable(getattr(session, "tool_history", None)):
        candidate = session.tool_history()
        if hasattr(candidate, "tools") and hasattr(candidate, "updates"):
            tool_history = candidate
    options = GenerateOptions(
        provider=target["provider"],
        model=target["model"],
        messages=messages,
        toolHistory=tool_history,
        tools=list(input_.tools) if input_.tools else None,
        maxTokens=max_tokens,
        sessionId=getattr(session, "id", None),
        purpose="compaction",
        signal=signal,
    )

    assembler = _Assembler()
    usage = None
    finish = None
    async for chunk in runtime.stream(options):
        assembler.push(chunk)
        if isinstance(chunk, UsageChunk):
            usage = chunk.usage
        elif isinstance(chunk, FinishChunk):
            finish = chunk.reason

    error = _finish_error(finish)
    if error is not None:
        raise error
    raw_output = assembler.blocks()
    summary = _summary_text(raw_output)
    if not any(block.text.strip() for block in summary):
        raise RuntimeError("summarization produced no text summary content")
    return SummaryResult(
        summary=summary,
        raw_output=raw_output,
        llm_stream_call=True,
        provider=target["provider"],
        model=target["model"],
        max_tokens=max_tokens,
        usage=usage,
    )


def _finish_error(finish: Any) -> BaseException | None:
    """Map a terminal summarization finish to its fail-closed error.

    :param finish: terminal finish reason, or ``None`` when the stream had none.
    :returns: the failure to raise, or ``None`` for a usable finish.
    """
    if finish is None:
        return HarnessError(
            "summarization stream ended without a finish chunk", "COMPACTION_SUMMARY_INCOMPLETE"
        )
    kind = getattr(finish, "kind", "error")
    if kind in ("error", "aborted"):
        failure = getattr(finish, "failure", None)
        message = getattr(failure, "message", "summarization call failed")
        code = getattr(failure, "code", "LLM_ERROR")
        return HarnessError(f"summarization failed: {message}", code,
                            details={"offloadImages": getattr(failure, "offloadImages", None)})
    if kind == "max-tokens":
        return HarnessError(
            "summarization truncated at the token cap (incomplete checkpoint)", "MAX_TOKENS"
        )
    return None


def _summary_text(blocks: Sequence[Any]) -> list[TextBlock]:
    """Keep only text blocks and reject visual output.

    :param blocks: raw provider output.
    :returns: the text blocks in order.
    :raises HarnessError: when the output contains an image block.
    """
    if any(getattr(block, "type", None) == "image" for block in blocks):
        raise HarnessError(
            "compaction summary cannot contain image output", "UNSUPPORTED_CONTENT"
        )
    return [block for block in blocks if isinstance(block, TextBlock)]
