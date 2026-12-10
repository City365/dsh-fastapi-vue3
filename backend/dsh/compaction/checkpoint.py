"""Durable checkpoint framing for a compacted range.

Port of ``packages/compaction/compaction/src/checkpoint.ts`` plus the framing
constants of ``compaction-basic/src/summarizer.ts``. A compaction replaces a
surface span with one synthesized ``user/message`` whose source marks it as a
checkpoint and whose content wraps the model's summary in a stable preamble and
tag pair, so the resumed conversation reads as established background rather
than as an instruction to obey.

Example:
    >>> source = compact_checkpoint_source("c-1")
    >>> source["kind"]
    'compact-checkpoint'
    >>> is_compact_checkpoint_source(source)
    True

Deviation:
    * The checkpoint source is returned as a JSON mapping rather than a model; the
      message contract validates it into
      :class:`~dsh.contracts.messages.CompactCheckpointSource`, so the logged
      record and the wire frame carry the same three fields.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from dsh.contracts.messages import TextBlock

__all__ = [
    "CHECKPOINT_PREAMBLE",
    "COMPACT_CHECKPOINT_KIND",
    "SUMMARY_CLOSE_TAG",
    "SUMMARY_OPEN_TAG",
    "compact_checkpoint_source",
    "frame_summary",
    "is_compact_checkpoint_source",
]

COMPACT_CHECKPOINT_KIND = "compact-checkpoint"
"""Message-source kind carried by a concrete compaction checkpoint."""

SUMMARY_OPEN_TAG = "<compacted-summary>"
"""Opening tag wrapping the structured summary."""

SUMMARY_CLOSE_TAG = "</compacted-summary>"
"""Closing tag wrapping the structured summary."""

CHECKPOINT_PREAMBLE = (
    "This is an automatically generated checkpoint condensing an earlier span of the "
    "conversation to free up context. Treat the captured context as established background "
    "and build on it without restating it. Continue the task directly from the messages that "
    "follow, without acknowledging this checkpoint."
)
"""Framing that makes the replacement user message established context."""


def compact_checkpoint_source(
    compaction_id: str, source_command_id: str | None = None
) -> dict[str, Any]:
    """Build the message source correlated with one compaction transaction.

    :param compaction_id: owning compaction identity.
    :param source_command_id: initiating manual command, when present.
    :returns: the checkpoint source as lossless JSON.
    """
    source: dict[str, Any] = {"kind": COMPACT_CHECKPOINT_KIND, "compactionId": compaction_id}
    if source_command_id is not None:
        source["sourceCommandId"] = source_command_id
    return source


def is_compact_checkpoint_source(source: Any) -> bool:
    """Test whether one message source identifies a compaction checkpoint.

    :param source: a restored message source, as a model or a JSON mapping.
    :returns: whether the source carries the checkpoint marker.
    """
    if isinstance(source, dict):
        return source.get("kind") == COMPACT_CHECKPOINT_KIND
    return getattr(source, "kind", None) == COMPACT_CHECKPOINT_KIND


def frame_summary(summary: Sequence[Any]) -> list[Any]:
    """Wrap raw summary blocks in the durable checkpoint framing.

    :param summary: safe, text-only model output.
    :returns: preamble and open tag, the summary blocks, then the close tag.
    """
    return [
        TextBlock(text=f"{CHECKPOINT_PREAMBLE}\n\n{SUMMARY_OPEN_TAG}"),
        *summary,
        TextBlock(text=SUMMARY_CLOSE_TAG),
    ]
