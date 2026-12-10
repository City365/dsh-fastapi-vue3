"""Behavior checks for the session log, surface folding, and JSONL storage.

The tests pin the two contracts the rest of the backend depends on: an append
never lands a record whose surface transition is invalid, and derived history is
exactly the surviving surface in fold order.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dsh.contracts.errors import SessionFormatError, SessionNotFoundError  # noqa: E402
from dsh.contracts.events import (  # noqa: E402
    AssistantMessageData,
    CompletedTurnEnd,
    EpochHeader,
    ReplaceSurfaceOp,
    RequestHeaderData,
    StepEndData,
    StepStartData,
    SystemMessageData,
    ToolResultData,
    TurnEndData,
    TurnStartData,
)
from dsh.contracts.llm import LlmCallConfig  # noqa: E402
from dsh.contracts.messages import (  # noqa: E402
    TextBlock,
    ToolCallBlock,
    UserMessage,
    create_assistant_message,
    create_system_message,
    create_tool_result_message,
    create_user_message,
)
from dsh.contracts.events import ToolCallData  # noqa: E402
from dsh.core.repair import (  # noqa: E402
    TOOL_NOT_STARTED,
    TOOL_OUTCOME_UNKNOWN,
    interrupted_turn_closers,
    open_turn_closers,
    repair_open_turn,
)
from dsh.core.session import (  # noqa: E402
    Session,
    SessionHeader,
    build_session_header,
    now_ms,
)
from dsh.core.surface import SurfaceError, derive_messages  # noqa: E402
from dsh.session.persistence_jsonl import JsonlSessionStore  # noqa: E402


def _user(text: str) -> UserMessage:
    """Build one user message carrying a single text block.

    :param text: message text.
    :returns: the user message.
    """
    return create_user_message([TextBlock(text=text)])


def _session() -> Session:
    """Build an empty detached session.

    :returns: a session with a synthesized current-format header.
    """
    return Session(build_session_header("s-test"))


# ---------------------------------------------------------------------------
# Append and observers
# ---------------------------------------------------------------------------


def test_append_assigns_contiguous_seq_and_broadcasts() -> None:
    """Every append takes the next sequence and notifies observers in order."""
    session = _session()
    seen: list[tuple[str, int]] = []
    unsubscribe = session.subscribe(lambda event: seen.append((event.type, event.seq)))

    first = session.append("turn/start", TurnStartData(turn=1))
    second = session.append("step/start", StepStartData(turn=1, step=1))

    assert (first.seq, second.seq) == (0, 1)
    assert session.last_seq == 1
    assert first.time <= now_ms()
    assert seen == [("turn/start", 0), ("step/start", 1)]

    unsubscribe()
    session.append("step/end", StepEndData(turn=1, step=1))
    assert len(seen) == 2


def test_empty_session_last_seq_is_minus_one() -> None:
    """An empty log reports ``-1`` so the next append is ``seq`` 0."""
    session = _session()
    assert session.last_seq == -1
    assert session.events == []
    assert session.append("turn/start", TurnStartData(turn=1)).seq == 0


def test_non_surface_event_rejects_surface_metadata() -> None:
    """A boundary event cannot claim a surface position."""
    session = _session()
    with pytest.raises(ValueError):
        session.append("turn/start", TurnStartData(turn=1), source_event_seqs=[0])
    with pytest.raises(ValueError):
        session.append("turn/start", TurnStartData(turn=1), surface_op=ReplaceSurfaceOp(startSeq=0, endSeq=0))


def test_unknown_event_type_is_refused() -> None:
    """Only the known event vocabulary can be appended."""
    session = _session()
    with pytest.raises(ValueError):
        session.append("mystery/event", {})


def test_tool_result_error_requires_is_error() -> None:
    """A failure payload must be reflected by the message flag."""
    session = _session()
    message = create_assistant_message([TextBlock(text="x")], "deepseek", "deepseek-chat")
    session.append("assistant/message", AssistantMessageData(turn=1, step=1, message=message), surface_op="append")
    ok_message = create_tool_result_message("call-1", [TextBlock(text="ok")], False)
    with pytest.raises(ValueError):
        session.append(
            "tool/result",
            ToolResultData(turn=1, step=1, message=ok_message, error={"name": "X", "code": "Y"}),
            surface_op="append",
            source_event_seqs=[0],
        )


# ---------------------------------------------------------------------------
# Surface folding
# ---------------------------------------------------------------------------


def test_replace_shadows_nodes_out_of_model_history() -> None:
    """A compaction replacement removes the summarized range from derivation."""
    session = _session()
    system = session.append(
        "system/message",
        SystemMessageData(turn=0, step=0, message=create_system_message("SYSTEM")),
        surface_op="append",
    )
    first = session.append("user/message", _user("one"), surface_op="append")
    second = session.append("user/message", _user("two"), surface_op="append")
    replacement = session.append(
        "user/message",
        _user("summary"),
        surface_op=ReplaceSurfaceOp(startSeq=first.seq, endSeq=second.seq),
        source_event_seqs=[first.seq, second.seq],
    )

    assert session.surface_nodes() == [system.seq, replacement.seq]
    messages = session.derive_messages()
    assert [type(message).__name__ for message in messages] == ["SystemMessage", "UserMessage"]
    assert messages[1].content[0].text == "summary"
    assert derive_messages(session.events) == messages


def test_replace_requires_every_shadowed_source() -> None:
    """An incomplete source citation is refused before the log changes."""
    session = _session()
    first = session.append("user/message", _user("one"), surface_op="append")
    second = session.append("user/message", _user("two"), surface_op="append")
    with pytest.raises(SurfaceError):
        session.append(
            "user/message",
            _user("summary"),
            surface_op=ReplaceSurfaceOp(startSeq=first.seq, endSeq=second.seq),
            source_event_seqs=[first.seq],
        )
    assert session.last_seq == second.seq


def test_replace_range_must_exist_in_surface() -> None:
    """Replacing a sequence that is not on the surface fails."""
    session = _session()
    session.append("user/message", _user("one"), surface_op="append")
    with pytest.raises(SurfaceError):
        session.append(
            "user/message",
            _user("summary"),
            surface_op=ReplaceSurfaceOp(startSeq=0, endSeq=5),
            source_event_seqs=[0],
        )


def test_system_head_protection() -> None:
    """Only a system message may rewrite the head at surface index 0."""
    session = _session()
    head = session.append(
        "system/message",
        SystemMessageData(turn=0, step=0, message=create_system_message("SYSTEM")),
        surface_op="append",
    )
    with pytest.raises(SurfaceError):
        session.append(
            "user/message",
            _user("hijack"),
            surface_op=ReplaceSurfaceOp(startSeq=head.seq, endSeq=head.seq),
            source_event_seqs=[head.seq],
        )
    rewritten = session.append(
        "system/message",
        SystemMessageData(turn=1, step=1, message=create_system_message("SYSTEM v2")),
        surface_op=ReplaceSurfaceOp(startSeq=head.seq, endSeq=head.seq),
        source_event_seqs=[head.seq],
    )
    assert session.surface_nodes() == [rewritten.seq]
    assert session.head_system_text() == "SYSTEM v2"


def test_developer_message_requires_matching_header_seq() -> None:
    """A tool-addition block needs the header it resolves against."""
    session = _session()
    payload = {
        "turn": 1,
        "step": 1,
        "message": {
            "id": "m-1",
            "role": "developer",
            "content": [{"type": "tool-addition", "toolName": "bash"}],
            "source": {"kind": "tool-registry"},
        },
    }
    with pytest.raises(ValueError):
        session.append("developer/message", payload, surface_op="append")


def test_request_header_refuses_empty_tools_and_system() -> None:
    """The logged header must omit empty tool lists and any system field."""
    session = _session()
    with pytest.raises(ValueError):
        session.append("request/header", RequestHeaderData(header=EpochHeader(config={}, tools=[])).model_dump())
    with pytest.raises(ValueError):
        session.append(
            "request/header",
            {"header": {"config": {}, "system": "nope"}, "reason": "initial"},
        )
    ok = session.append(
        "request/header",
        RequestHeaderData(header=EpochHeader(config=LlmCallConfig().model_dump(), tools=None), reason="initial"),
    )
    assert ok.type == "request/header"


# ---------------------------------------------------------------------------
# JSONL store
# ---------------------------------------------------------------------------


def _store(tmp_path: Path) -> JsonlSessionStore:
    """Build a store rooted inside a temporary directory.

    :param tmp_path: pytest temporary directory.
    :returns: the store.
    """
    return JsonlSessionStore(tmp_path / "sessions", clock=lambda: 1_700_000_000_000)


def test_store_create_writes_header_and_flushes_events(tmp_path: Path) -> None:
    """Created sessions persist TS Line-1 header in JSONL plus sidecar metadata."""
    store = _store(tmp_path)
    session = store.create(cwd=str(tmp_path), model="deepseek-chat", title="demo")

    meta_file = tmp_path / "sessions" / session.id / "meta.json"
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert meta["version"] == 4
    assert meta["id"] == session.id
    assert meta["isSeeded"] is False
    assert meta["title"] == "demo"
    assert meta["model"] == "deepseek-chat"

    session.append("turn/start", TurnStartData(turn=1))
    session.append("user/message", _user("hello"), surface_op="append")

    log_file = tmp_path / "sessions" / session.id / "session.v4.jsonl"
    lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["type"] == "session"
    assert lines[0]["version"] == 4
    assert lines[0]["id"] == session.id
    assert "title" not in lines[0]
    assert "model" not in lines[0]
    assert [line["type"] for line in lines[1:]] == ["turn/start", "user/message"]
    assert lines[1]["seq"] == 0
    assert lines[2]["surfaceOp"] == "append"
    assert "sourceEventSeqs" not in lines[2]


def test_store_round_trip_preserves_messages(tmp_path: Path) -> None:
    """A reopened session derives the same history it derived live."""
    store = _store(tmp_path)
    session = store.create(cwd=None, model="deepseek-chat")
    session.append("turn/start", TurnStartData(turn=1))
    session.append("user/message", _user("hello"), surface_op="append")
    live = session.derive_messages()

    store.close()
    reopened = JsonlSessionStore(store.root).get(session.id)
    assert reopened.last_seq == session.last_seq
    assert [message.model_dump() for message in reopened.derive_messages()] == [
        message.model_dump() for message in live
    ]


def test_store_returns_one_live_instance_per_id(tmp_path: Path) -> None:
    """Repeat lookups share the live session instead of stealing its writer."""
    store = _store(tmp_path)
    session = store.create(cwd=None, model="deepseek-chat")
    assert store.get(session.id) is session

    session.append("turn/start", TurnStartData(turn=1))
    reopened = store.get(session.id)
    assert reopened is session
    assert reopened.last_seq == 0
    assert store.export_jsonl(session.id).count("\n") == 2


def test_store_get_missing_session_raises(tmp_path: Path) -> None:
    """Looking up an unknown id fails with the coded error."""
    store = _store(tmp_path)
    assert store.open("nope") is None
    with pytest.raises(SessionNotFoundError):
        store.get("nope")


def test_store_refuses_unknown_required_event_type(tmp_path: Path) -> None:
    """An unknown non-plugin event type is refused instead of skipped."""
    store = _store(tmp_path)
    session = store.create(cwd=None, model="deepseek-chat")
    log_file = tmp_path / "sessions" / session.id / "session.v4.jsonl"
    store.close()
    log_file.write_text(
        json.dumps({"type": "mystery/event", "seq": 0, "time": 1, "data": {}}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SessionFormatError):
        store.get(session.id)


def test_store_refuses_non_contiguous_sequence(tmp_path: Path) -> None:
    """A gap in the log is a format failure, not a silent repair."""
    store = _store(tmp_path)
    session = store.create(cwd=None, model="deepseek-chat")
    log_file = tmp_path / "sessions" / session.id / "session.v4.jsonl"
    store.close()
    log_file.write_text(
        json.dumps({"type": "turn/start", "seq": 2, "time": 1, "data": {"turn": 1}}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SessionFormatError):
        store.get(session.id)


def test_store_list_and_delete(tmp_path: Path) -> None:
    """The list reports counts and the delete removes the directory."""
    store = _store(tmp_path)
    session = store.create(cwd=None, model="deepseek-chat", title="first")
    session.append("turn/start", TurnStartData(turn=1))
    session.append("turn/end", TurnEndData(turn=1, reason=CompletedTurnEnd()))

    summaries = store.list()
    assert [summary.id for summary in summaries] == [session.id]
    assert summaries[0].turnCount == 1
    assert summaries[0].eventCount == 2
    assert summaries[0].title == "first"
    assert summaries[0].model == "deepseek-chat"

    exported = store.export_jsonl(session.id)
    assert exported.count("\n") == 3
    store.delete(session.id)
    assert store.open(session.id) is None
    with pytest.raises(SessionNotFoundError):
        store.delete(session.id)


def test_header_round_trip_and_validation() -> None:
    """Headers keep camelCase fields and refuse other format versions."""
    header = build_session_header(
        "s-1",
        {"cwd": "D:/work", "origin": "subagent", "delegationDepth": 2, "agentPreset": "default"},
        title="t",
        clock=lambda: 42,
    )
    record = header.to_dict()
    assert record == {
        "version": 4,
        "id": "s-1",
        "createdAt": 42,
        "isSeeded": False,
        "cwd": "D:/work",
        "origin": "subagent",
        "delegationDepth": 2,
        "agentPreset": "default",
        "title": "t",
    }
    assert SessionHeader.from_dict(record) == header
    with pytest.raises(ValueError):
        SessionHeader.from_dict({**record, "version": 3})


# ---------------------------------------------------------------------------
# Tail repair
# ---------------------------------------------------------------------------


def _open_turn_with_dangling_call() -> tuple[Session, int]:
    """Build a log that crashed after requesting a tool call.

    :returns: the session and the seq of the dangling ``tool/call``.
    """
    session = _session()
    session.append("turn/start", TurnStartData(turn=1))
    session.append("user/message", _user("go"), surface_op="append")
    session.append("step/start", StepStartData(turn=1, step=1))
    message = create_assistant_message(
        [ToolCallBlock(id="call-1", name="echo", arguments="{}")], "deepseek", "deepseek-chat"
    )
    session.append("assistant/message", AssistantMessageData(turn=1, step=1, message=message), surface_op="append")
    call = session.append(
        "tool/call", ToolCallData(turn=1, step=1, callId="call-1", name="echo", arguments="{}")
    )
    return session, call.seq


def test_repair_closes_an_interrupted_turn() -> None:
    """An unanswered call gains a result, then the step and turn close."""
    session, call_seq = _open_turn_with_dangling_call()

    appended = repair_open_turn(session)

    assert appended == 3
    assert [event.type for event in session.events[-3:]] == ["tool/result", "step/end", "turn/end"]
    result = session.last_event_of("tool/result")
    assert result.data.message.isError is True
    assert result.data.error["code"] == TOOL_OUTCOME_UNKNOWN
    assert list(result.sourceEventSeqs) == [call_seq]
    assert session.last_event_of("turn/end").data.reason.kind == "interrupted"
    assert [message.role for message in session.derive_messages()] == ["user", "assistant", "tool"]


def test_repair_is_a_no_op_for_a_balanced_log() -> None:
    """A closed turn receives no synthetic closers."""
    session = _session()
    session.append("turn/start", TurnStartData(turn=1))
    session.append("user/message", _user("go"), surface_op="append")
    session.append("turn/end", TurnEndData(turn=1, reason=CompletedTurnEnd()))

    assert open_turn_closers(session.events) == []
    assert repair_open_turn(session) == 0
    assert len(session.events) == 3


def test_repair_reports_a_call_that_never_started() -> None:
    """A requested call with no recorded start says it never ran."""
    session = _session()
    session.append("turn/start", TurnStartData(turn=1))
    session.append("user/message", _user("go"), surface_op="append")
    session.append("step/start", StepStartData(turn=1, step=1))
    message = create_assistant_message(
        [ToolCallBlock(id="call-9", name="echo", arguments="{}")], "deepseek", "deepseek-chat"
    )
    session.append("assistant/message", AssistantMessageData(turn=1, step=1, message=message), surface_op="append")

    closers = interrupted_turn_closers(session.events)

    assert [closer.type for closer in closers] == ["tool/result", "step/end", "turn/end"]
    assert closers[0].data.error["code"] == TOOL_NOT_STARTED
    assert closers[0].source_event_seqs is None
