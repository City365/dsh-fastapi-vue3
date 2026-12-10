"""Phase 1 tests: Python Cordis-equivalent microkernel, projections, auth, pagination, /api/mux."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from dsh.contracts.events import (
    AssistantAttemptData,
    AssistantMessageData,
    CompletedTurnEnd,
    ErrorTurnEnd,
    RequestContext,
    StepEndData,
    StepStartData,
    TurnEndData,
    TurnStartData,
)
from dsh.contracts.llm import LlmFailure, TokenUsage
from dsh.contracts.messages import TextBlock, create_assistant_message, create_user_message
from dsh.core.session import Session, build_session_header
from dsh.runtime import Context, apply_patch_layers
from dsh.server.app import create_app
from dsh.server.state import build_state
from dsh.session.projection import ProjectionCache, build_default_projections


# ---------------------------------------------------------------------------
# Runtime microkernel (Context / DI / Waterfall / Patch layers)
# ---------------------------------------------------------------------------


async def test_context_effects_di_isolation_and_waterfalls() -> None:
    log: list[str] = []
    root = Context(label="root")

    # Effect LIFO unwinding on child scope dispose.
    child = root.fork(label="child")
    child.effect(lambda: log.append("first"))
    child.effect(lambda: log.append("second"))
    await child.dispose_async()
    assert log == ["second", "first"]

    # Reactive inject activates when all deps appear and disposes when withdrawn.
    active_events: list[str] = []
    root.inject(["db", "cache"], lambda scope: (
        active_events.append("activated"),
        scope.effect(lambda: active_events.append("deactivated")),
    ))
    assert active_events == []
    drop_db = root.provide("db", {"name": "sqlite"})
    assert active_events == []
    root.provide("cache", {"name": "mem"})
    assert active_events == ["activated"]
    drop_db()
    assert active_events == ["activated", "deactivated"]

    # Isolated service realm keeps preset-private services from leaking out.
    preset_scope = root.fork(label="preset", isolate=["planMode"])
    preset_scope.provide("planMode", {"active": True})
    assert preset_scope.get("planMode") == {"active": True}
    assert root.get("planMode") is None

    # Waterfall delegation and short-circuiting.
    async def wrap_add(val: int, next_fn: Any) -> int:
        return (await next_fn(val + 1)) * 10

    root.waterfall_on("calc", wrap_add)
    res = await root.waterfall("calc", 2, terminal=lambda v: v + 5)
    assert res == 80  # (2 + 1 + 5) * 10

    # Short-circuit without calling next.
    root.waterfall_on("calc", lambda val, _next: 999)
    assert await root.waterfall("calc", 2, terminal=lambda v: v) == 9990  # outer wrap * 10

    await root.dispose_async()


def test_patch_layer_composition() -> None:
    base = [
        {
            "insert": [
                {"id": "llm", "name": "dsh-llm", "config": {"retries": 2}},
                {"id": "tool-bash", "name": "dsh-tool-bash"},
            ]
        }
    ]
    web_overlay = [
        {"id": "llm", "config": {"retries": 5}},
        {"id": "tool-bash", "disabled": True},
        {"insert": [{"id": "ui-chat", "name": "dsh-ui-chat"}]},
    ]
    rows = apply_patch_layers([base, web_overlay])
    by_id = {row.id: row for row in rows}
    assert [r.id for r in rows] == ["llm", "tool-bash", "ui-chat"]
    assert by_id["llm"].config == {"retries": 5}
    assert by_id["tool-bash"].disabled is True


# ---------------------------------------------------------------------------
# SessionProjectionRegistry + ProjectionCache
# ---------------------------------------------------------------------------


def test_session_projections_fold_incrementally_and_persist_cache(tmp_path: Path) -> None:
    cache = ProjectionCache(tmp_path / "projcache")
    registry = build_default_projections(cache=cache)
    session = Session(build_session_header("s-proj", {"cwd": str(tmp_path)}))
    registry.attach(session)

    session.append("turn/start", TurnStartData(turn=1))
    session.append("user/message", create_user_message([TextBlock(text="explain compaction")]), surface_op="append")
    session.append("step/start", StepStartData(turn=1, step=1))
    session.append("request/context", RequestContext(provider="deepseek", model="deepseek-flash", contextWindow=1048576))
    session.append(
        "assistant/message",
        AssistantMessageData(
            turn=1,
            step=1,
            message=create_assistant_message([TextBlock(text="Compaction summarizes older messages.")], "deepseek", "deepseek-flash"),
            usage=TokenUsage(inputTokens=100, cacheReadTokens=200, outputTokens=50, totalTokens=350),
        ),
        surface_op="append",
    )
    session.append("step/end", StepEndData(turn=1, step=1))
    session.append("turn/end", TurnEndData(turn=1, reason=CompletedTurnEnd()))

    snap = registry.snapshot(session)
    assert snap["sessionStats"]["turns"] == 1
    assert snap["sessionStats"]["steps"] == 1
    assert snap["sessionStats"]["totalTokens"] == 350
    assert snap["turnBoundary"] == {"turn": 1, "step": 1, "turnOpen": False, "stepOpen": False}
    assert snap["modelSelection"] == {"provider": "deepseek", "model": "deepseek-flash", "contextWindow": 1048576}
    assert snap["turnOutline"][0]["promptPreview"] == "explain compaction"
    assert snap["turnOutline"][0]["replyPreview"].startswith("Compaction summarizes")
    assert snap["conversationContinuation"] == {"eligible": False, "failureSeq": None}

    # Verify cache was persisted on turn/end.
    cached = cache.load(session.id, session.last_seq)
    assert cached is not None
    assert cached["sessionStats"]["totalTokens"] == 350

    # Turn 2 fails with RATE_LIMIT -> conversationContinuation becomes eligible.
    session.append("turn/start", TurnStartData(turn=2))
    session.append("user/message", create_user_message([TextBlock(text="continue")]), surface_op="append")
    session.append("assistant/attempt", AssistantAttemptData(turn=2, step=1, stream=[]))
    end_ev = session.append(
        "turn/end",
        TurnEndData(turn=2, reason=ErrorTurnEnd(error=LlmFailure(message="429", code="RATE_LIMIT", status=429))),
    )
    assert registry.snapshot(session)["conversationContinuation"] == {
        "eligible": True,
        "failureSeq": end_ev.seq,
    }


# ---------------------------------------------------------------------------
# Auth token gating, cursor pagination, and /api/mux WebSocket
# ---------------------------------------------------------------------------


def test_auth_token_middleware_and_cookie_exchange(tmp_path: Path) -> None:
    state = build_state(tmp_path)
    app = create_app(state, auth_token="secret-token-xyz")
    client = TestClient(app)

    # Health stays public; /api/sessions is gated with 401.
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/sessions").status_code == 401
    assert client.get("/api/auth/status").json() == {"required": True, "authenticated": False}

    # Bearer header admits.
    ok = client.get("/api/sessions", headers={"Authorization": "Bearer secret-token-xyz"})
    assert ok.status_code == 200

    # /api/auth/connect sets HttpOnly cookie.
    conn = client.post("/api/auth/connect", json={"token": "secret-token-xyz"})
    assert conn.status_code == 200
    assert client.get("/api/sessions").status_code == 200
    assert client.get("/api/access").json()["methods"]["session/create"] is True


def test_cursor_pagination_and_mux_websocket(tmp_path: Path) -> None:
    state = build_state(tmp_path)
    app = create_app(state)
    client = TestClient(app)

    created = client.post("/api/sessions", json={"provider": "mock", "model": "mock-echo"}).json()["session"]
    sid = created["header"]["id"]
    session = state.session(sid)
    for i in range(1, 6):
        session.append("turn/start", TurnStartData(turn=i))
        session.append("turn/end", TurnEndData(turn=i, reason=CompletedTurnEnd()))

    # Snapshot with limit=4 returns last 4 events + hasMore=True + projections.
    page = client.get(f"/api/sessions/{sid}?limit=4").json()
    assert len(page["events"]) == 4
    assert page["hasMore"] is True
    assert page["oldestSeq"] == 6
    assert page["projections"]["sessionStats"]["turns"] == 5
    assert len(page["projections"]["turnOutline"]) == 5

    # Backward pagination via ?before=6&limit=4.
    older = client.get(f"/api/sessions/{sid}/events?before=6&limit=4").json()
    assert [e["seq"] for e in older["events"]] == [2, 3, 4, 5]
    assert older["hasMore"] is True

    # Multiplexed WebSocket (/api/mux) supports session + global channels over one socket.
    with client.websocket_connect("/api/mux") as ws:
        ws.send_json({"type": "subscribe", "channel": "global"})
        assert ws.receive_json() == {"type": "subscribed", "channel": "global"}

        ws.send_json({"type": "subscribe", "channel": "session", "sessionId": sid, "limit": 2})
        snap_frame = ws.receive_json()
        assert snap_frame["type"] == "snapshot"
        assert snap_frame["sessionId"] == sid
        assert len(snap_frame["payload"]["events"]) == 2
        assert snap_frame["payload"]["hasMore"] is True

        # Updating settings pushes global settings/updated frame over the same mux socket.
        client.put("/api/settings", json={"temperature": 0.4})
        global_frame = ws.receive_json()
        assert global_frame["type"] == "global"
        assert global_frame["event"] == "settings/updated"
        assert global_frame["data"]["temperature"] == 0.4
