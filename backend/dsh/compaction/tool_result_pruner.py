"""Replay-safe, model-free tool-result pruning aligned 1:1 with DeepSeek Harness 0.2.2-rc.5.

Port of ``packages/compaction/compaction-tool-result-pruner/src/{config,index}.ts``:
measures text blocks in Unicode code points (``len(text)`` in Python) and replaces
over-budget middle spans (default ``thresholdChars = 8192``, ``headChars = 4096``,
``tailChars = 1024``) with ``PRUNE_MARKER`` while preserving non-text blocks
(such as ``ImageBlock``) in original order.

Earlier log events are never modified: each landed replacement writes an adjacent
``compaction/prune`` shadow-price event followed by a ``tool/result`` event with
``surfaceOp = {"op": "replace", "startSeq": seq, "endSeq": seq}`` and
``sourceEventSeqs = [seq]``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from dsh.contracts.events import CompactionPruneData, ToolResultData
from dsh.contracts.messages import ContentBlock, TextBlock, ToolResultMessage, extract_text_content
from dsh.core.session import Session

__all__ = [
    "DEFAULT_HEAD_CHARS",
    "DEFAULT_TAIL_CHARS",
    "DEFAULT_THRESHOLD_CHARS",
    "PRUNE_MARKER",
    "PruneConfig",
    "PruneResult",
    "PrunedEntry",
    "ToolResultPruner",
    "code_point_length",
    "resolve_prune_config",
]

PRUNE_MARKER = "\n\n[... tool result middle pruned ...]\n\n"
"""Fixed marker substituted for every removed middle span (matches 0.2.2-rc.5)."""

DEFAULT_THRESHOLD_CHARS = 8192
"""Unicode code-point budget above which a tool result is pruned."""

DEFAULT_HEAD_CHARS = 4096
"""Leading Unicode code points retained from a pruned tool result."""

DEFAULT_TAIL_CHARS = 1024
"""Trailing Unicode code points retained from a pruned tool result."""


def code_point_length(text: str) -> int:
    """Count Unicode code points in ``text``."""
    return len(text)


@dataclass(frozen=True, slots=True)
class PruneConfig:
    """Validated character-budget pruning configuration matching 0.2.2-rc.5.

    :param thresholdChars: positive integer character threshold above which pruning triggers.
    :param headChars: non-negative leading character budget kept verbatim.
    :param tailChars: non-negative trailing character budget kept verbatim.
    """

    thresholdChars: int = DEFAULT_THRESHOLD_CHARS
    headChars: int = DEFAULT_HEAD_CHARS
    tailChars: int = DEFAULT_TAIL_CHARS

    def __post_init__(self) -> None:
        _assert_positive_int("thresholdChars", self.thresholdChars)
        _assert_non_negative_int("headChars", self.headChars)
        _assert_non_negative_int("tailChars", self.tailChars)
        emitted = self.headChars + code_point_length(PRUNE_MARKER) + self.tailChars
        if emitted > self.thresholdChars:
            raise ValueError(
                f"ToolResultPruneConfig: headChars + marker + tailChars ({emitted}) "
                f"must be at most thresholdChars ({self.thresholdChars})"
            )


def _assert_positive_int(name: str, value: Any) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"ToolResultPruneConfig: {name} ({value!r}) must be a positive integer")


def _assert_non_negative_int(name: str, value: Any) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"ToolResultPruneConfig: {name} ({value!r}) must be a non-negative integer")


def resolve_prune_config(raw: dict[str, Any] | PruneConfig | None = None) -> PruneConfig:
    """Resolve and validate raw pruning configuration into an immutable :class:`PruneConfig`."""
    if raw is None:
        return PruneConfig()
    if isinstance(raw, PruneConfig):
        return raw
    allowed = {"thresholdChars", "headChars", "tailChars"}
    for key in raw:
        if key not in allowed:
            raise ValueError(
                f'ToolResultPruneConfig: unknown key "{key}" '
                "(allowed: thresholdChars, headChars, tailChars)"
            )
    return PruneConfig(
        thresholdChars=raw.get("thresholdChars", DEFAULT_THRESHOLD_CHARS),
        headChars=raw.get("headChars", DEFAULT_HEAD_CHARS),
        tailChars=raw.get("tailChars", DEFAULT_TAIL_CHARS),
    )


@dataclass(frozen=True, slots=True)
class PrunedEntry:
    """One landed prune replacement."""

    originalSeq: int
    replacementSeq: int
    callId: str
    charsBefore: int
    charsAfter: int


@dataclass(frozen=True, slots=True)
class PruneResult:
    """Aggregate result of one :meth:`ToolResultPruner.prune_session` pass."""

    pruned: list[PrunedEntry]
    charsRemoved: int


class ToolResultPruner:
    """Deterministic head/middle/tail character pruning for current tool-result surface nodes.

    :param meter: conversation meter providing ``estimate_message``; ``None``
        falls back to ``ceil(chars / 4) + 4``.
    :param config: character budget policy.
    """

    def __init__(self, meter: Any = None, *, config: PruneConfig | dict[str, Any] | None = None) -> None:
        self.meter = meter
        self.config = resolve_prune_config(config)

    # -- measurement ------------------------------------------------------

    def estimate(self, message: Any) -> int:
        """Price one message with the meter, or with the fixed text fallback."""
        if self.meter is not None:
            return int(self.meter.estimate_message(message))
        text = extract_text_content(list(message.content))
        return math.ceil(len(text) / 4) + 4

    def measure_content(self, blocks: Sequence[ContentBlock]) -> int:
        """Measure text content in Unicode code points; non-text blocks cost zero."""
        total = 0
        for block in blocks:
            if isinstance(block, TextBlock):
                total += code_point_length(block.text)
        return total

    def prune_content(self, blocks: Sequence[ContentBlock]) -> list[ContentBlock] | None:
        """Replace an over-budget text middle while retaining rich-block order.

        Returns ``None`` when total text code points are within ``thresholdChars``.
        """
        total_chars = self.measure_content(blocks)
        if total_chars <= self.config.thresholdChars:
            return None

        removed_start = self.config.headChars
        removed_end = total_chars - self.config.tailChars
        pruned: list[ContentBlock] = []
        consumed = 0
        marker_inserted = False

        for block in blocks:
            if not isinstance(block, TextBlock):
                pruned.append(block)
                continue

            text = block.text
            block_len = len(text)
            block_start = consumed
            block_end = block_start + block_len
            head_end = min(block_len, max(0, removed_start - block_start))
            tail_start = min(block_len, max(0, removed_end - block_start))
            intersects_removed = block_start < removed_end and block_end > removed_start
            marker = PRUNE_MARKER if (intersects_removed and not marker_inserted) else ""
            if marker:
                marker_inserted = True
            rebuilt = text[:head_end] + marker + text[tail_start:]
            if rebuilt:
                pruned.append(TextBlock(text=rebuilt))
            consumed = block_end

        if not marker_inserted:
            raise RuntimeError("tool-result prune: failed to locate the removed text span")
        chars_after = self.measure_content(pruned)
        if chars_after > self.config.thresholdChars or chars_after >= total_chars:
            raise RuntimeError("tool-result prune: replacement must be smaller and within threshold")
        return pruned

    # -- pruning ----------------------------------------------------------

    def prune_session(self, session: Session) -> PruneResult:
        """Prune every over-budget tool result from one stable current-surface snapshot.

        :param session: session whose current surface is rewritten.
        :returns: landed replacements and aggregate Unicode code-point savings.
        """
        candidates: list[tuple[int, Any]] = []
        for seq in list(session.surface.nodes):
            event = session.event_at(seq)
            if getattr(event, "type", None) == "tool/result":
                candidates.append((seq, event))

        pruned_entries: list[PrunedEntry] = []
        chars_removed = 0
        for seq, event in candidates:
            original = session.derive_event_message(event)
            if not isinstance(original, ToolResultMessage):
                continue
            content = self.prune_content(original.content)
            if content is None:
                continue
            chars_before = self.measure_content(original.content)
            chars_after = self.measure_content(content)
            message = ToolResultMessage(
                id=original.id,
                content=content,
                source=original.source,
                toolCallId=original.toolCallId,
                isError=original.isError,
            )
            session.append(
                "compaction/prune",
                CompactionPruneData(
                    shadowedRange={"start": seq, "end": seq},
                    shadowedSeqs=[seq],
                    shadowedTokenCount=self.estimate(original),
                ),
            )
            data = ToolResultData(
                turn=event.data.turn,
                step=event.data.step,
                message=message,
                error=getattr(event.data, "error", None),
                meta=getattr(event.data, "meta", None),
            )
            replacement = session.append(
                "tool/result",
                data,
                surface_op={"op": "replace", "startSeq": seq, "endSeq": seq},
                source_event_seqs=[seq],
            )
            pruned_entries.append(
                PrunedEntry(
                    originalSeq=seq,
                    replacementSeq=replacement.seq,
                    callId=original.toolCallId,
                    charsBefore=chars_before,
                    charsAfter=chars_after,
                )
            )
            chars_removed += chars_before - chars_after
        return PruneResult(pruned=pruned_entries, charsRemoved=chars_removed)
