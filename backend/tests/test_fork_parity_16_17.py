"""Regression tests for DSH 0.2.2-rc.5 session fork parity (#16, #17)."""

from __future__ import annotations

from pathlib import Path

import pytest

from dsh.contracts import (
    AssistantMessageData,
    StepEndData,
    StepStartData,
    TextBlock,
    TurnEndData,
    TurnStartData,
    create_assistant_message,
    create_user_message,
)
from dsh.contracts.events import CompletedTurnEnd
from dsh.core.fork import fork_session, latest_completed_prefix_boundary
from dsh.session.persistence_jsonl import JsonlSessionStore


def test_16_default_fork_stops_at_latest_completed_turn_and_rejects_empty(tmp_path: Path) -> None:
    """#16: Omitted boundary matches 0.2.2-rc.5 latestCompletedPrefixBoundary()."""
    store = JsonlSessionStore(tmp_path / "sessions")

    # Empty session: cannot default-fork
    empty = store.create(cwd=str(tmp_path), model="mock-echo")
    assert latest_completed_prefix_boundary(empty.events) is None
    with pytest.raises(ValueError, match="before any turn has completed"):
        fork_session(store, empty)

    # First turn still open (no turn/end): cannot default-fork
    src = store.create(cwd=str(tmp_path), model="mock-echo", title="Main")
    src.append("turn/start", TurnStartData(turn=1), time=1_700_000_000_001)
    src.append("user/message", create_user_message([TextBlock(text="t1")]), time=1_700_000_000_002)
    with pytest.raises(ValueError, match="before any turn has completed"):
        fork_session(store, src)

    # Complete turn 1
    src.append("step/start", StepStartData(turn=1, step=1), time=1_700_000_000_003)
    src.append(
        "assistant/message",
        AssistantMessageData(
            turn=1,
            step=1,
            message=create_assistant_message([TextBlock(text="a1")], "mock", "mock-echo"),
        ),
        time=1_700_000_000_004,
    )
    src.append("step/end", StepEndData(turn=1, step=1), time=1_700_000_000_005)
    t1_end = src.append("turn/end", TurnEndData(turn=1, reason=CompletedTurnEnd()), time=1_700_000_000_006)

    # Open turn 2 in flight (turn/start + user/message)
    src.append("turn/start", TurnStartData(turn=2), time=1_700_000_000_010)
    src.append("user/message", create_user_message([TextBlock(text="t2 in progress")]), time=1_700_000_000_011)

    assert latest_completed_prefix_boundary(src.events) == t1_end.seq
    forked = fork_session(store, src)

    # Fork inherits strictly 0..t1_end.seq plus session/end-seed, with NO synthetic ForkedTurnEnd
    assert len(forked.events) == t1_end.seq + 2
    assert forked.events[-1].type == "session/end-seed"
    assert all(ev.type != "turn/end" or ev.seq == t1_end.seq for ev in forked.events)
    assert len(forked.derive_messages()) == 2
    store.close()


def test_17_fork_preserves_original_event_timestamps_and_end_seed_time(tmp_path: Path) -> None:
    """#17: Inherited events retain exact original timestamps and session/end-seed takes boundary time."""
    store = JsonlSessionStore(tmp_path / "sessions")
    src = store.create(cwd=str(tmp_path), model="mock-echo", title="Timeline")
    times = [1_700_000_001_000, 1_700_000_002_000, 1_700_000_003_000, 1_700_000_004_000, 1_700_000_005_000, 1_700_000_006_000]
    src.append("turn/start", TurnStartData(turn=1), time=times[0])
    src.append("user/message", create_user_message([TextBlock(text="hello")]), time=times[1])
    src.append("step/start", StepStartData(turn=1, step=1), time=times[2])
    src.append(
        "assistant/message",
        AssistantMessageData(
            turn=1,
            step=1,
            message=create_assistant_message([TextBlock(text="world")], "mock", "mock-echo"),
        ),
        time=times[3],
    )
    src.append("step/end", StepEndData(turn=1, step=1), time=times[4])
    src.append("turn/end", TurnEndData(turn=1, reason=CompletedTurnEnd()), time=times[5])

    forked = fork_session(store, src)
    assert [ev.time for ev in forked.events[: len(times)]] == times
    end_seed = forked.events[len(times)]
    assert end_seed.type == "session/end-seed"
    assert end_seed.time == times[-1]
    store.close()


def test_side_fork_api_uses_exact_cut_and_persists_origin(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from dsh.server.app import create_app
    from dsh.server.state import build_state

    state = build_state(tmp_path)
    src = state.store.create(cwd=str(tmp_path))
    src.append("turn/start", TurnStartData(turn=1), time=41)
    src.append("user/message", create_user_message([TextBlock(text="after cut")]), time=42)
    src.append("turn/end", TurnEndData(turn=1, reason=CompletedTurnEnd()), time=43)
    delegated = state.store.create(cwd=str(tmp_path), header_meta={"origin": "subagent"})
    delegated.append("turn/start", TurnStartData(turn=1))
    path = f"/api/sessions/{src.id}/fork"
    with TestClient(create_app(state)) as client:
        for invalid in ({"atSeq": False}, {"atSeq": -1}, {"atSeq": 3},
                        {"atSeq": 0, "upToTurn": 1}, {"origin": "subagent"}):
            assert 400 <= client.post(path, json=invalid).status_code < 500
        rejected = client.post(f"/api/sessions/{delegated.id}/fork", json={"origin": "side", "atSeq": 0})
        assert rejected.status_code == 400
        before = client.post(path, json={"atSeq": 0, "origin": "side"})
        before.raise_for_status()
        child = before.json()["session"]
        assert [row["type"] for row in child["events"]] == ["turn/start", "session/end-seed", "turn/end"]
        assert [row["time"] for row in child["events"]] == [41, 41, 41]
        assert child["events"][-1]["data"]["reason"]["kind"] == "forked"
        assert child["header"]["parentSession"] == src.id
        ordinary = client.post(path, json={"upToSeq": 1}).json()["session"]
        assert ordinary["events"][2]["type"] == "session/end-seed"
        assert ordinary["header"].get("parentSession") is None
    reopened = JsonlSessionStore(tmp_path / "sessions")
    try:
        restored = reopened.get(child["header"]["id"])
        assert (restored.header.origin, restored.header.parentSession) == ("side", src.id)
    finally:
        reopened.close()
