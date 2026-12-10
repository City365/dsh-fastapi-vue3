"""Lossless compact representation of one model-stream attempt.

1:1 port of ``packages/llm/llm/src/assistant-stream.ts``. ``accumulate`` packs
delta runs into :class:`~dsh.contracts.llm.TextChunksRecord`,
``ReasoningChunksRecord``, and ``ToolCallChunksRecord`` records and keeps every
other chunk as a raw ``chunk`` record; ``expand`` reconstructs the exact timed
chunk sequence, including every original delta boundary and timestamp.

Deviation: timestamps are validated as safe integers exactly like the source,
but Python integers are unbounded, so the bound is enforced explicitly rather
than by the numeric type.
"""

from __future__ import annotations

from typing import Any, Iterable

from pydantic import TypeAdapter

from ..contracts.llm import (
    AssistantStreamRecord,
    FinishChunk,
    RawChunkRecord,
    ReasoningChunksRecord,
    ReasoningDeltaChunk,
    StreamChunk,
    TextChunksRecord,
    TextDeltaChunk,
    TimedStreamChunk,
    ToolCallChunksRecord,
    ToolCallDeltaChunk,
    UsageChunk,
    BlockStartChunk,
    BlockEndChunk,
)

MAX_SAFE_INTEGER = 2**53 - 1
"""Largest integer ``Number.isSafeInteger`` accepts in the TypeScript source."""

_STREAM_CHUNK: TypeAdapter[StreamChunk] = TypeAdapter(StreamChunk)
_ASSISTANT_RECORD: TypeAdapter[AssistantStreamRecord] = TypeAdapter(AssistantStreamRecord)


def _safe_time(value: Any) -> int:
    """Validate one absolute stream timestamp.

    :param value: candidate timestamp in epoch milliseconds.
    :returns: the timestamp as ``int``.
    :raises ValueError: when the value is not a safe integer.
    """
    if isinstance(value, bool) or not isinstance(value, int) or abs(value) > MAX_SAFE_INTEGER:
        raise ValueError(f"Assistant stream time must be a safe integer, got {value!r}")
    return value


def _safe_index(value: Any, label: str) -> int:
    """Validate one block index.

    :param value: candidate zero-based block index.
    :param label: record label used in the failure message.
    :returns: the index as ``int``.
    :raises ValueError: when the value is not a non-negative safe integer.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > MAX_SAFE_INTEGER:
        raise ValueError(f"{label} index must be a non-negative safe integer")
    return value


def _safe_gap(previous: int, following: int) -> int | None:
    """Return the timestamp gap between two members when it round-trips exactly.

    :param previous: previous member timestamp.
    :param following: following member timestamp.
    :returns: the gap, or ``None`` when the pair cannot be represented safely.
    """
    gap = following - previous
    if not isinstance(gap, int) or abs(gap) > MAX_SAFE_INTEGER:
        return None
    return gap if previous + gap == following else None


def _snapshot_chunk(chunk: StreamChunk | dict[str, Any]) -> StreamChunk:
    """Detach one chunk into a validated copy.

    :param chunk: a stream chunk payload.
    :returns: a detached chunk of the same concrete type.
    :raises ValueError: when the payload is not a valid stream chunk.
    """
    if isinstance(chunk, dict):
        return _STREAM_CHUNK.validate_python(chunk)
    dumped = chunk.model_dump(by_alias=True)
    validated = _STREAM_CHUNK.validate_python(dumped)
    if type(validated) is not type(chunk):  # noqa: E721 - discriminator must agree with the payload
        raise ValueError("Assistant stream chunk type changed while snapshotting")
    return validated


def _timed(value: TimedStreamChunk | dict[str, Any]) -> tuple[int, StreamChunk]:
    """Split one timed chunk into its timestamp and detached chunk.

    :param value: a timed chunk payload.
    :returns: the validated timestamp and chunk.
    """
    raw = value if isinstance(value, dict) else value.model_dump(by_alias=True)
    if not isinstance(raw, dict) or "time" not in raw or "chunk" not in raw:
        raise ValueError("Assistant stream value must carry time and chunk")
    return _safe_time(raw["time"]), _snapshot_chunk(raw["chunk"])


def accumulate(chunks: Iterable[TimedStreamChunk | dict[str, Any]]) -> list[AssistantStreamRecord]:
    """Compact one attempt's timed chunks into lossless stream records.

    :param chunks: timed chunks in stream order, as models or plain mappings.
    :returns: compact records; delta runs are packed, every other chunk is raw.
    :raises ValueError: when a timestamp, index, or delta payload is invalid.
    """
    records: list[Any] = []
    last_time: list[int] = []

    for candidate in chunks:
        time, chunk = _timed(candidate)
        previous = records[-1] if records else None

        if isinstance(chunk, TextDeltaChunk | ReasoningDeltaChunk):
            _safe_index(chunk.index, chunk.type)
            record_type = "text-chunks" if isinstance(chunk, TextDeltaChunk) else "reasoning-chunks"
            gap = (
                _safe_gap(last_time[-1], time)
                if previous is not None and previous["type"] == record_type
                else None
            )
            if previous is not None and previous["type"] == record_type and previous["index"] == chunk.index and gap is not None:
                previous["dt"].append(gap)
                previous["texts"].append(chunk.text)
                last_time[-1] = time
            else:
                records.append(
                    {
                        "type": record_type,
                        "time0": time,
                        "index": chunk.index,
                        "dt": [],
                        "texts": [chunk.text],
                    }
                )
                last_time.append(time)
            continue

        if isinstance(chunk, ToolCallDeltaChunk):
            _safe_index(chunk.index, chunk.type)
            if len(chunk.id) == 0 or chunk.name == "":
                records.append({"type": "chunk", "time": time, "chunk": chunk})
                last_time.append(time)
                continue
            gap = (
                _safe_gap(last_time[-1], time)
                if previous is not None and previous["type"] == "tool-call-chunks"
                else None
            )
            if (
                previous is not None
                and previous["type"] == "tool-call-chunks"
                and previous["index"] == chunk.index
                and previous["id"] == chunk.id
                and previous["name"] == chunk.name
                and gap is not None
            ):
                previous["dt"].append(gap)
                previous["args"].append(chunk.argumentsDelta)
                last_time[-1] = time
            else:
                records.append(
                    {
                        "type": "tool-call-chunks",
                        "time0": time,
                        "index": chunk.index,
                        "dt": [],
                        "id": chunk.id,
                        "name": chunk.name,
                        "args": [chunk.argumentsDelta],
                    }
                )
                last_time.append(time)
            continue

        if isinstance(chunk, BlockStartChunk | BlockEndChunk | UsageChunk | FinishChunk):
            records.append({"type": "chunk", "time": time, "chunk": chunk})
            last_time.append(time)
            continue

        raise ValueError(f"Unsupported stream chunk {type(chunk).__name__}")

    return [_ASSISTANT_RECORD.validate_python(record) for record in records]


def expand(records: Iterable[AssistantStreamRecord | dict[str, Any]]) -> list[TimedStreamChunk]:
    """Expand compact records back into the exact timed chunk sequence.

    :param records: compact records from one durable assistant settlement.
    :returns: timed chunks with every original delta boundary and timestamp.
    :raises ValueError: when a record or reconstructed timestamp is invalid.
    """
    chunks: list[TimedStreamChunk] = []
    for candidate in records:
        record = candidate if not isinstance(candidate, dict) else _ASSISTANT_RECORD.validate_python(candidate)
        if isinstance(record, RawChunkRecord):
            chunks.append(TimedStreamChunk(time=_safe_time(record.time), chunk=_snapshot_chunk(record.chunk)))
            continue

        label = record.type
        time0 = _safe_time(record.time0)
        _safe_index(record.index, label)
        if isinstance(record, ToolCallChunksRecord):
            if len(record.id) == 0:
                raise ValueError("tool-call-chunks id must be a non-empty string")
            if record.name is not None and len(record.name) == 0:
                raise ValueError("tool-call-chunks name must be a non-empty string")
            members: list[str] = record.args
        elif isinstance(record, TextChunksRecord | ReasoningChunksRecord):
            members = record.texts
        else:  # pragma: no cover - discriminated union is closed
            raise ValueError(f"Unsupported Assistant stream record {label}")
        if len(members) == 0:
            raise ValueError(f"{label} members must be non-empty")
        if len(record.dt) != len(members) - 1:
            raise ValueError(f"{label} dt length must be one less than its members")

        time = time0
        for position, member in enumerate(members):
            if position > 0:
                gap = record.dt[position - 1]
                if isinstance(gap, bool) or not isinstance(gap, int):
                    raise ValueError(f"{label} dt must contain safe integers")
                time += gap
                if abs(time) > MAX_SAFE_INTEGER:
                    raise ValueError(f"{label} member times must stay safe integers")
            if isinstance(record, TextChunksRecord):
                chunk: StreamChunk = TextDeltaChunk(index=record.index, text=member)
            elif isinstance(record, ReasoningChunksRecord):
                chunk = ReasoningDeltaChunk(index=record.index, text=member)
            else:
                assert isinstance(record, ToolCallChunksRecord)
                chunk = ToolCallDeltaChunk(
                    index=record.index,
                    id=record.id,
                    name=record.name,
                    argumentsDelta=member,
                )
            chunks.append(TimedStreamChunk(time=time, chunk=chunk))
    return chunks


# ---------------------------------------------------------------------------
# Record-level readers — mirror the same-named readers in assistant-stream.ts
# ---------------------------------------------------------------------------


def _has_non_whitespace(text: str) -> bool:
    """Whether one fragment carries any non-whitespace character.

    :param text: candidate fragment.
    :returns: ``True`` when the fragment is not blank.
    """
    return text.strip() != ""


def is_token_delta(chunk: StreamChunk) -> bool:
    """Whether one chunk carries the model's first output token.

    :param chunk: any stream chunk.
    :returns: ``True`` for a non-empty text, reasoning, or tool-argument fragment.
    """
    if isinstance(chunk, TextDeltaChunk | ReasoningDeltaChunk):
        return chunk.text != ""
    if isinstance(chunk, ToolCallDeltaChunk):
        return chunk.argumentsDelta != "" or chunk.name is not None
    return False


def is_visible_chunk(chunk: StreamChunk) -> bool:
    """Whether one chunk alone contributes reader-visible transcript content.

    :param chunk: any stream chunk.
    :returns: whether a transcript reader would see this chunk.
    """
    if isinstance(chunk, TextDeltaChunk | ReasoningDeltaChunk):
        return _has_non_whitespace(chunk.text)
    if isinstance(chunk, BlockStartChunk):
        return chunk.blockType not in ("text", "reasoning", "tool-call")
    if isinstance(chunk, BlockEndChunk):
        block = chunk.block
        if block.type == "tool-call":
            return False
        if block.type in ("text", "reasoning"):
            return _has_non_whitespace(block.text)
        return True
    return False


def join_assistant_stream_text(records: Iterable[AssistantStreamRecord]) -> str:
    """Join every streamed text-delta fragment in stream order.

    :param records: compact records from one durable assistant settlement.
    :returns: the joined visible text, excluding reasoning and tool arguments.
    """
    parts: list[str] = []
    for record in records:
        if isinstance(record, TextChunksRecord):
            parts.append("".join(record.texts))
        elif isinstance(record, RawChunkRecord) and isinstance(record.chunk, TextDeltaChunk):
            parts.append(record.chunk.text)
    return "".join(parts)


__all__ = [
    "MAX_SAFE_INTEGER",
    "accumulate",
    "expand",
    "is_token_delta",
    "is_visible_chunk",
    "join_assistant_stream_text",
]
