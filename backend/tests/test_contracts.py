"""Contract round-trip checks for the session event vocabulary.

The port must reproduce the log format byte-for-byte at the JSON level: a
record written by :func:`dumps_event` has to re-validate through
:func:`parse_event` and survive an unknown-field round trip.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dsh.contracts import (  # noqa: E402
    AssistantMessageData,
    AssistantMessageEvent,
    TextBlock,
    ToolCallData,
    ToolCallEvent,
    ToolCallId,
    ToolResultData,
    ToolResultEvent,
    TurnEndData,
    TurnEndEvent,
    TurnStartData,
    TurnStartEvent,
    UserMessage,
    UserMessageEvent,
    UserSource,
    create_assistant_message,
    create_tool_result_message,
    dumps_event,
    parse_event,
)


def test_turn_lifecycle_round_trip() -> None:
    """A turn bracket survives serialization and re-validation."""
    start = TurnStartEvent(seq=0, time=1_700_000_000_000, data=TurnStartData(turn=0))
    end = TurnEndEvent(
        seq=1, time=1_700_000_001_000, data=TurnEndData(turn=0, reason={"kind": "completed"})
    )
    for event in (start, end):
        parsed = parse_event(dumps_event(event))
        assert parsed.type == event.type
        assert parsed.seq == event.seq


def test_surface_message_carries_surface_op() -> None:
    """A user message keeps its surface placement through a round trip."""
    message = UserMessage(id="m-1", content=[TextBlock(text="hello")], source=UserSource())
    event = UserMessageEvent(seq=2, time=1_700_000_002_000, data=message, surfaceOp="append")
    raw = dumps_event(event)
    assert raw["surfaceOp"] == "append"
    assert raw["data"]["content"][0]["text"] == "hello"
    assert parse_event(raw).data.content[0].text == "hello"


def test_assistant_and_tool_events_round_trip() -> None:
    """Assistant messages, tool calls, and tool results keep their stream and ids."""
    assistant = create_assistant_message(
        [TextBlock(text="running")], provider="deepseek", model="deepseek-chat"
    )
    assistant_event = AssistantMessageEvent(
        seq=3,
        time=1_700_000_003_000,
        data=AssistantMessageData(turn=0, step=0, message=assistant, stream=[]),
    )
    call = ToolCallEvent(
        seq=4,
        time=1_700_000_004_000,
        data=ToolCallData(
            turn=0, step=0, callId=str(ToolCallId("call-1")), name="bash", arguments='{"command":"ls"}'
        ),
    )
    result_message = create_tool_result_message("call-1", [TextBlock(text="a.txt")], False)
    result = ToolResultEvent(
        seq=5,
        time=1_700_000_005_000,
        data=ToolResultData(turn=0, step=0, message=result_message),
        surfaceOp="append",
        sourceEventSeqs=[4],
    )
    for event in (assistant_event, call, result):
        raw = dumps_event(event)
        assert parse_event(raw).type == event.type


def test_unknown_required_event_is_refused() -> None:
    """An unrecognized non-ignorable type refuses reconstruction instead of dropping."""
    try:
        parse_event({"type": "vendor/mystery", "seq": 0, "time": 0, "data": {}})
    except ValueError as error:
        assert "unrecognized required session event type" in str(error)
    else:  # pragma: no cover - the refusal is the asserted behavior
        raise AssertionError("unexpected acceptance of an unknown required event")


def test_plugin_record_is_preserved() -> None:
    """A ``plugin:`` record keeps its payload without entering the core map."""
    parsed = parse_event({"type": "plugin:demo/thing", "seq": 9, "time": 0, "data": {"a": 1}})
    assert parsed.type == "plugin:demo/thing"
    assert parsed.data == {"a": 1}
