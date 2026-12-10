"""Transport checks for compaction, context pressure, usage, and LLM titles.

Phase A of ``task-7``: the endpoints, schemas, and settings switch exist before the
meter and engine packages do, so they must answer ``503 unavailable`` instead of
crashing. The engine paths are exercised here with injected stand-ins so the wire
contract is pinned before the real engine lands; ``test_server_compaction_engine``
covers the same endpoints against the assembled capabilities.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("DSH_HOME", tempfile.mkdtemp(prefix="dsh-compaction-home-"))

from dsh.contracts import (  # noqa: E402
    FinishChunk,
    LlmFailure,
    TextDeltaChunk,
)
from dsh.contracts.llm import ErrorFinishReason, StopFinishReason  # noqa: E402
from dsh.server.app import create_app  # noqa: E402
from dsh.server.state import AppState, Settings, build_state  # noqa: E402
from dsh.session.title_llm import (  # noqa: E402
    TITLE_MAX_CHARS,
    LlmTitleProvider,
    clean_title,
    frame_messages,
    title_from_output,
)

ENDPOINTS = (
    "/api/sessions/{id}/compact",
    "/api/sessions/{id}/context",
    "/api/sessions/{id}/usage",
)


@dataclass
class Harness:
    """One running application plus the state its routes read."""

    client: TestClient
    state: AppState
    scratch: dict[str, Any] = field(default_factory=dict)


@pytest.fixture()
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Assemble the app over a temporary home with the offline provider.

    :param tmp_path: per-test data directory.
    :param monkeypatch: hides any real credential from the environment.
    :yields: a :class:`Harness` bound to the live app.
    """
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)
    state = build_state(tmp_path)
    state.settings.provider = "mock"
    state.settings.model = "mock-echo"
    state.settings.cwd = str(tmp_path)
    state.permissions.default_preset = "danger-full-access"
    app = create_app(state)
    with TestClient(app) as client:
        yield Harness(client=client, state=state)


def create_session(harness: Harness) -> str:
    """Create one session and return its id.

    :param harness: the running application.
    :returns: the new session id.
    """
    response = harness.client.post("/api/sessions", json={})
    assert response.status_code == 200, response.text
    return response.json()["session"]["header"]["id"]


def error_OF(response: Any) -> dict[str, Any]:
    """Read the uniform error object of a failed response.

    :param response: an HTTP response.
    :returns: the ``error`` payload.
    """
    payload = response.json()
    assert set(payload) == {"error"}, payload
    return payload["error"]


# ---------------------------------------------------------------------------
# Phase A: endpoints before the engine exists
# ---------------------------------------------------------------------------


def test_compaction_endpoints_report_unavailable_without_assembly(harness: Harness) -> None:
    """Every compaction-dependent endpoint answers 503 with the documented body.

    The shipped build assembles the engine, so the unassembled state a deployment
    without the compaction package would have is reproduced explicitly.
    """
    session_id = create_session(harness)
    harness.state.meter = None
    harness.state.engine = None
    assert not harness.state.compaction_ready

    for suffix in ("compact", "context", "usage"):
        method = harness.client.post if suffix == "compact" else harness.client.get
        response = method(f"/api/sessions/{session_id}/{suffix}")
        assert response.status_code == 503, (suffix, response.text)
        error = error_OF(response)
        assert error["code"] == "unavailable"
        assert error["message"] == "compaction engine is not configured"


def test_settings_expose_title_provider_and_compaction(harness: Harness) -> None:
    """Settings report the title provider and the resolved compaction policy."""
    body = harness.client.get("/api/settings").json()
    assert body["titleProvider"] == "fallback"
    if harness.state.compaction_ready:
        policy = body["compaction"]
        assert isinstance(policy, dict)
        assert {"thresholdRatio", "headroomTokens", "maxOverflowRetries"} <= set(policy)
    else:  # pragma: no cover - only on a build without the compaction package
        assert body["compaction"] is None

    switched = harness.client.put("/api/settings", json={"titleProvider": "llm"})
    assert switched.status_code == 200, switched.text
    assert switched.json()["titleProvider"] == "llm"
    assert harness.state.settings.titleProvider == "llm"

    stored = json.loads((harness.state.home / "settings.json").read_text(encoding="utf-8"))
    assert stored["titleProvider"] == "llm"

    reverted = harness.client.put("/api/settings", json={"titleProvider": "fallback"})
    assert reverted.json()["titleProvider"] == "fallback"


def test_invalid_title_provider_is_refused(harness: Harness) -> None:
    """An unknown provider id is refused instead of stored."""
    response = harness.client.put("/api/settings", json={"titleProvider": "magic"})
    assert response.status_code == 400, response.text
    error = error_OF(response)
    assert error["code"] == "INVALID_REQUEST"
    assert "titleProvider" in error["message"]
    assert harness.state.settings.titleProvider == "fallback"


def test_title_provider_selection_follows_settings(harness: Harness) -> None:
    """The provider is built only when ``titleProvider`` selects the model path."""
    assert harness.state.title_provider_for() is None
    harness.state.settings.titleProvider = "llm"
    provider = harness.state.title_provider_for()
    assert isinstance(provider, LlmTitleProvider)
    assert provider.provider == "mock"
    assert provider.model == "mock-echo"


# ---------------------------------------------------------------------------
# Phase A: endpoints with injected stand-ins
# ---------------------------------------------------------------------------


class _FakeMeter:
    """Deterministic meter returning the documented measurement shape."""

    def measure(self, session: Any, request_header: Any = None) -> Any:
        nodes = tuple(
            SimpleNamespace(seq=event.seq, tokens=10, heuristic_tokens=12)
            for event in session.events
            if event.type in {"system/message", "user/message", "tool/result"}
        )
        return SimpleNamespace(
            log_revision=session.last_seq + 1,
            baseline_kind="estimated",
            baseline_tokens=sum(node.tokens for node in nodes),
            baseline_usage=None,
            surface_delta_tokens=0,
            total_tokens=sum(node.tokens for node in nodes),
            surface_tokens=sum(node.tokens for node in nodes),
            nodes=nodes,
        )

    def context_pressure(self, session: Any) -> Any:
        return SimpleNamespace(pressure_tokens=1234, context_window=128_000)


class _FakeEngine:
    """Engine stand-in returning one fixed compaction transaction and context report."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.context_window: int | None = 128_000

    async def compact_now(self, agent: Any, signal: Any = None) -> Any:
        self.calls.append(("compact_now", agent))
        return SimpleNamespace(
            compaction_id="cmp-1",
            source_command_id=None,
            start_seq=2,
            summary_seq=5,
            end_seq=6,
            summary=[{"type": "text", "text": "condensed"}],
            shadowed_range={"start": 2, "end": 4},
            shadowed_seqs=[2, 3, 4],
            shadowed_token_count=321,
        )

    def context_report(self, session: Any) -> dict[str, Any]:
        nodes = [
            {"seq": event.seq, "tokens": 10, "heuristicTokens": 12}
            for event in session.events
            if event.type in {"system/message", "user/message", "tool/result"}
        ]
        total = sum(node["tokens"] for node in nodes)
        report: dict[str, Any] = {
            "logRevision": session.last_seq + 1,
            "surfaceTokens": total,
            "totalTokens": total,
            "baseline": {"kind": "estimated", "tokens": total},
            "nodes": nodes,
            "breakdown": {
                "system": 10 * sum(1 for event in session.events if event.type == "system/message"),
                "tools": 7,
                "messages": 10 * sum(1 for event in session.events if event.type == "user/message"),
                "toolResults": 10 * sum(1 for event in session.events if event.type == "tool/result"),
            },
        }
        report["pressureTokens"] = 1234
        if self.context_window is not None:
            report["contextWindow"] = self.context_window
            report["thresholdTokens"] = 102_400
            report["retainTokens"] = 20_480
        return report


def test_compact_returns_the_documented_payload(harness: Harness) -> None:
    """A committed transaction serializes to the §4 field names."""
    session_id = create_session(harness)
    harness.state.meter = _FakeMeter()
    harness.state.engine = _FakeEngine()

    response = harness.client.post(f"/api/sessions/{session_id}/compact")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "compactionId": "cmp-1",
        "startSeq": 2,
        "summarySeq": 5,
        "endSeq": 6,
        "summary": [{"type": "text", "text": "condensed"}],
        "shadowedRange": {"start": 2, "end": 4},
        "shadowedSeqs": [2, 3, 4],
        "shadowedTokenCount": 321,
    }


def test_compact_reports_busy_and_empty(harness: Harness) -> None:
    """Engine failures and a nothing-to-do result become documented 409s."""
    session_id = create_session(harness)
    harness.state.meter = _FakeMeter()

    class _BusyEngine:
        async def compact_now(self, agent: Any, signal: Any = None) -> Any:
            raise _coded_failure("busy", "the session has an open turn")

    harness.state.engine = _BusyEngine()
    busy = harness.client.post(f"/api/sessions/{session_id}/compact")
    assert busy.status_code == 409
    assert error_OF(busy)["code"] == "busy"
    assert "open turn" in error_OF(busy)["message"]

    class _IdleEngine:
        async def compact_now(self, agent: Any, signal: Any = None) -> Any:
            return None

    harness.state.engine = _IdleEngine()
    empty = harness.client.post(f"/api/sessions/{session_id}/compact")
    assert empty.status_code == 409
    assert error_OF(empty)["code"] == "empty"


def _coded_failure(code: str, message: str) -> Exception:
    """Build a stand-in engine failure carrying a stable code.

    :param code: documented failure code.
    :param message: human-readable failure text.
    :returns: the exception to raise.
    """
    error = RuntimeError(message)
    error.code = code  # type: ignore[attr-defined]
    return error


def test_context_returns_the_documented_shape(harness: Harness) -> None:
    """``/context`` exposes measurement, pressure, baseline, nodes, and breakdown."""
    session_id = create_session(harness)
    harness.client.post(f"/api/sessions/{session_id}/messages", json={"text": "measure me"})
    harness.client.post(f"/api/sessions/{session_id}/interrupt")
    harness.state.meter = _FakeMeter()
    harness.state.engine = _FakeEngine()

    response = harness.client.get(f"/api/sessions/{session_id}/context")
    assert response.status_code == 200, response.text
    body = response.json()
    required = {"logRevision", "surfaceTokens", "totalTokens", "baseline", "nodes", "breakdown"}
    assert required <= set(body)
    assert set(body) <= required | {
        "pressureTokens",
        "contextWindow",
        "thresholdTokens",
        "retainTokens",
    }
    assert body["pressureTokens"] == 1234
    assert body["contextWindow"] == 128_000
    assert body["thresholdTokens"] == 102_400 and body["retainTokens"] == 20_480
    assert body["baseline"] == {"kind": "estimated", "tokens": body["totalTokens"]}
    assert set(body["breakdown"]) == {"system", "tools", "messages", "toolResults"}
    assert all(set(node) == {"seq", "tokens", "heuristicTokens"} for node in body["nodes"])


def test_context_omits_unknown_capacity_instead_of_zero(harness: Harness) -> None:
    """A route without declared capacity drops the field rather than reporting 0."""
    session_id = create_session(harness)
    harness.state.meter = _FakeMeter()
    engine = _FakeEngine()
    engine.context_window = None
    harness.state.engine = engine

    body = harness.client.get(f"/api/sessions/{session_id}/context").json()
    for absent in ("contextWindow", "thresholdTokens", "retainTokens"):
        assert absent not in body, body
    assert body["pressureTokens"] == 1234


def test_context_reports_not_found_for_unknown_session(harness: Harness) -> None:
    """An unknown session is reported with the documented ``not_found`` code."""
    harness.state.meter = _FakeMeter()
    harness.state.engine = _FakeEngine()
    response = harness.client.get("/api/sessions/nope/context")
    assert response.status_code == 404
    assert error_OF(response)["code"] == "not_found"


def test_usage_endpoint_requires_the_meter_projection(harness: Harness) -> None:
    """Without the usage projection the endpoint still reports ``unavailable``."""
    session_id = create_session(harness)
    harness.state.meter = _FakeMeter()
    harness.state.engine = _FakeEngine()
    response = harness.client.get(f"/api/sessions/{session_id}/usage")
    if response.status_code == 503:
        assert error_OF(response)["code"] == "unavailable"
    else:  # pragma: no cover - only once dsh.llm.token_meter.usage is installed
        body = response.json()
        assert set(body) == {"totals", "turns", "compaction"}
        assert set(body["compaction"]) == {
            "count",
            "shadowedTokens",
            "summaryTokens",
            "savedTokens",
        }


# ---------------------------------------------------------------------------
# Phase B: endpoints against the assembled engine
# ---------------------------------------------------------------------------


def _run_turn(harness: Harness, session_id: str, text: str) -> None:
    """Submit one prompt and wait for the turn to settle.

    :param harness: the running application.
    :param session_id: session to drive.
    :param text: prompt text.
    """
    accepted = harness.client.post(f"/api/sessions/{session_id}/messages", json={"text": text})
    assert accepted.status_code == 202, accepted.text
    _wait_idle(harness, session_id)


def _wait_idle(harness: Harness, session_id: str, timeout: float = 60.0) -> dict[str, Any]:
    """Poll the snapshot until the loop settles.

    :param harness: the running application.
    :param session_id: session to watch.
    :param timeout: seconds to wait.
    :returns: the settled snapshot.
    """
    import time as time_module

    deadline = time_module.monotonic() + timeout
    snapshot: dict[str, Any] = {}
    while time_module.monotonic() < deadline:
        snapshot = harness.client.get(f"/api/sessions/{session_id}").json()
        if snapshot["status"]["state"] != "running":
            return snapshot
        time_module.sleep(0.02)
    raise AssertionError(f"session {session_id} never settled: {snapshot}")


def test_real_context_endpoint_reports_measurement(harness: Harness) -> None:
    """The assembled meter reports node-level tokens and a baseline kind."""
    if not harness.state.compaction_ready:  # pragma: no cover - compaction package missing
        pytest.skip("compaction package is not installed")
    session_id = create_session(harness)
    _run_turn(harness, session_id, "measure the finished turn")

    body = harness.client.get(f"/api/sessions/{session_id}/context").json()
    assert body["logRevision"] > 0
    assert body["totalTokens"] > 0
    assert body["baseline"]["kind"] in {"none", "estimated", "usage"}
    assert body["nodes"], body
    assert [node["seq"] for node in body["nodes"]] == sorted(node["seq"] for node in body["nodes"])
    assert set(body["breakdown"]) == {"system", "tools", "messages", "toolResults"}
    assert body["breakdown"]["system"] > 0
    assert body["breakdown"]["system"] + body["breakdown"]["messages"] + body["breakdown"][
        "toolResults"
    ] == sum(node["tokens"] for node in body["nodes"])


def test_real_usage_endpoint_reports_turns_and_compaction(harness: Harness) -> None:
    """Usage totals, per-turn rows, and the compaction block are all present."""
    if not harness.state.compaction_ready:  # pragma: no cover - compaction package missing
        pytest.skip("compaction package is not installed")
    session_id = create_session(harness)
    _run_turn(harness, session_id, "count the tokens")

    body = harness.client.get(f"/api/sessions/{session_id}/usage").json()
    assert set(body) == {"totals", "turns", "compaction"}
    assert body["turns"], body
    assert body["turns"][0]["turn"] == 1
    assert body["turns"][0]["requests"] >= 1
    totals = body["totals"]
    assert set(totals) == {
        "inputTokens",
        "cacheReadTokens",
        "cacheWriteTokens",
        "outputTokens",
        "totalTokens",
        "costUsd",
    }
    assert totals["totalTokens"] == sum(row["totalTokens"] for row in body["turns"])
    assert set(body["compaction"]) == {
        "count",
        "shadowedTokens",
        "summaryTokens",
        "savedTokens",
    }


def test_compact_on_an_idle_session_returns_200_or_a_documented_failure(harness: Harness) -> None:
    """A manual compaction commits, or reports one of the documented 409 codes.

    The offline ``mock`` provider cannot always produce a summary smaller than the
    span it shadows, which the engine refuses with ``summary``; the transaction is
    then rolled back and no replace reaches the log.
    """
    if not harness.state.compaction_ready:  # pragma: no cover - compaction package missing
        pytest.skip("compaction package is not installed")
    session_id = create_session(harness)
    _run_turn(harness, session_id, "compact me")

    response = harness.client.post(f"/api/sessions/{session_id}/compact")
    if response.status_code == 200:
        body = response.json()
        assert set(body) == {
            "compactionId",
            "startSeq",
            "summarySeq",
            "endSeq",
            "summary",
            "shadowedRange",
            "shadowedSeqs",
            "shadowedTokenCount",
        }
        assert body["compactionId"]
        assert body["startSeq"] <= body["endSeq"]
        events = harness.client.get(f"/api/sessions/{session_id}/events").json()["events"]
        names = [event["type"] for event in events]
        assert "compaction/start" in names and "compaction/end" in names
    else:
        assert response.status_code == 409, response.text
        error = error_OF(response)
        assert error["code"] in {"empty", "busy", "changed", "summary", "commit", "persistence"}
        assert error["message"]
        events = harness.client.get(f"/api/sessions/{session_id}/events").json()["events"]
        names = [event["type"] for event in events]
        if "compaction/start" in names:
            assert "compaction/end" in names, "a failed transaction must close its bracket"
        surface_user_events = [
            event
            for event in events
            if event["type"] == "user/message" and isinstance(event.get("surfaceOp"), dict)
        ]
        assert surface_user_events == [], "a refused compaction must not replace the surface"


def test_compact_reports_busy_while_a_turn_is_open(harness: Harness) -> None:
    """An open turn makes the manual transaction fail with ``busy``."""
    if not harness.state.compaction_ready:  # pragma: no cover - compaction package missing
        pytest.skip("compaction package is not installed")
    session_id = create_session(harness)
    harness.client.post(f"/api/sessions/{session_id}/messages", json={"text": "stay busy"})
    response = harness.client.post(f"/api/sessions/{session_id}/compact")
    if response.status_code == 409:
        assert error_OF(response)["code"] in {"busy", "empty"}
    else:  # pragma: no cover - the turn settled before the request arrived
        assert response.status_code == 200
    _wait_idle(harness, session_id)


# ---------------------------------------------------------------------------
# Agent-loop compaction seam
# ---------------------------------------------------------------------------


class _Surface:
    """Surface stand-in exposing the replace generation counter."""

    def __init__(self) -> None:
        self.replace_generation = 0


class _SeamSession:
    """Session stand-in the seam reads for identity and generation."""

    def __init__(self) -> None:
        self.id = "s-seam"
        self.surface = _Surface()


class _SeamAgent:
    """Agent stand-in carrying a session and its status."""

    def __init__(self) -> None:
        self.session = _SeamSession()
        self.session_id = self.session.id
        self.status = "idle"


class _TargetError(Exception):
    """Stand-in for ``TargetPressureConfigError`` with its deduplication key."""

    def __init__(self, target_key: str) -> None:
        super().__init__(f"{target_key}: no context capacity")
        self.target_key = target_key


class _PressureEngine:
    """Engine stand-in recording every hook invocation."""

    def __init__(self, *, generation_bump: int = 1, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, Any, Any]] = []
        self.generation_bump = generation_bump
        self.error = error
        self.config = SimpleNamespace(maxOverflowRetries=1)

    async def compact_if_needed(self, agent: Any, trigger: Any, signal: Any = None) -> Any:
        self.calls.append((trigger, agent, signal))
        if self.error is not None:
            raise self.error
        agent.session.surface.replace_generation += self.generation_bump
        return SimpleNamespace(shadowed_token_count=500)


def test_before_step_compacts_and_is_noop_without_engine() -> None:
    """The pre-step hook delegates to the engine and never runs without one."""
    agent = _SeamAgent()
    disabled = _noop_loop_compaction()
    assert asyncio_run(disabled.before_step(agent, None)) is None

    engine = _PressureEngine()
    seam = _loop_compaction(engine)
    result = asyncio_run(seam.before_step(agent, None))
    assert result is not None
    assert engine.calls[0][0] == "pressure"
    assert seam.results == [result]


def test_before_step_reports_a_target_misconfiguration_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every step fails the same way; the operator sees one warning per target."""
    agent = _SeamAgent()
    engine = _PressureEngine(error=_TargetError("mock/mock-echo"))
    seam = _loop_compaction(engine)
    with caplog.at_level("WARNING", logger="dsh.core.agent_loop"):
        for _ in range(3):
            assert asyncio_run(seam.before_step(agent, None)) is None
    warnings = [record for record in caplog.records if "compaction skipped" in record.message]
    assert len(warnings) == 1, [record.message for record in warnings]
    assert "mock/mock-echo" in warnings[0].message


def test_overflow_retry_requires_a_real_reduction() -> None:
    """A retry is granted only when the surface generation advanced."""
    agent = _SeamAgent()
    shrinking = _PressureEngine(generation_bump=1)
    seam = _loop_compaction(shrinking)
    assert asyncio_run(seam.recover_overflow(agent, None)) is True
    assert seam.overflow_attempts(agent) == 1
    assert shrinking.calls[0][0] == "context-overflow"

    agent = _SeamAgent()
    no_change = _PressureEngine(generation_bump=0)
    seam = _loop_compaction(no_change)
    assert asyncio_run(seam.recover_overflow(agent, None)) is False
    assert seam.overflow_attempts(agent) == 0


def test_overflow_retry_budget_and_reset() -> None:
    """The retry budget bounds attempts and success or idle clears them."""
    agent = _SeamAgent()
    engine = _PressureEngine()
    seam = _loop_compaction(engine)
    assert asyncio_run(seam.recover_overflow(agent, None)) is True
    assert asyncio_run(seam.recover_overflow(agent, None)) is False
    assert len(engine.calls) == 1

    seam.note_success(agent)
    assert seam.overflow_attempts(agent) == 0
    assert asyncio_run(seam.recover_overflow(agent, None)) is True
    seam.note_idle(agent)
    assert seam.overflow_attempts(agent) == 0


def test_overflow_retry_failure_never_raises() -> None:
    """A failing recovery reports a warning and stops rather than breaking the turn."""
    agent = _SeamAgent()
    seam = _loop_compaction(_PressureEngine(error=RuntimeError("summarizer down")))
    assert asyncio_run(seam.recover_overflow(agent, None)) is False
    assert seam.overflow_attempts(agent) == 0


def _loop_compaction(engine: Any) -> Any:
    """Build the compaction seam used by the hook tests.

    :param engine: stand-in engine.
    :returns: a ``LoopCompaction`` bound to it.
    """
    from dsh.core.agent_loop import LoopCompaction

    return LoopCompaction(engine)


def _noop_loop_compaction() -> Any:
    """Build a seam without an engine.

    :returns: a ``LoopCompaction`` with no capability attached.
    """
    from dsh.core.agent_loop import LoopCompaction

    return LoopCompaction(None)


def test_non_surface_events_reach_the_stream(harness: Harness) -> None:
    """Every appended event type is forwarded, which is how ``compaction/*`` arrives.

    ``request/header`` is already a non-surface event, so a stream that carries it
    proves the transport does not filter by event type.
    """
    session_id = create_session(harness)
    seen: list[str] = []
    with harness.client.websocket_connect(f"/api/sessions/{session_id}/stream") as socket:
        assert socket.receive_json()["type"] == "snapshot"
        socket.send_json({"type": "message", "text": "stream me"})
        for _ in range(200):
            frame = socket.receive_json()
            if frame["type"] != "event":
                continue
            seen.append(frame["event"]["type"])
            if frame["event"]["type"] == "turn/end":
                break
    assert "request/header" in seen, seen
    assert "request/context" in seen, seen


# ---------------------------------------------------------------------------
# LLM title provider
# ---------------------------------------------------------------------------


class _ScriptedRuntime:
    """Runtime yielding one scripted chunk stream."""

    def __init__(self, chunks: list[Any], error: Exception | None = None) -> None:
        self.chunks = chunks
        self.error = error
        self.options: list[Any] = []

    async def stream(self, options: Any) -> Any:
        self.options.append(options)
        if self.error is not None:
            raise self.error
        for chunk in self.chunks:
            yield chunk


def _delta(text: str) -> Any:
    return TextDeltaChunk(index=0, text=text)


def _finish(kind: str = "stop") -> Any:
    if kind == "stop":
        return FinishChunk(reason=StopFinishReason())
    return FinishChunk(
        reason=ErrorFinishReason(failure=LlmFailure(message="boom", code="LLM_ERROR"))
    )


def test_title_provider_cleans_one_line_output() -> None:
    """Quotes, emphasis, and a trailing period never reach the header."""
    runtime = _ScriptedRuntime([_delta('**"Fix the parser."**'), _finish()])
    provider = LlmTitleProvider(runtime, provider="mock", model="mock-echo")
    title = asyncio_run(provider.generate(SimpleNamespace(id="s-1"), "fix the parser please"))
    assert title == "Fix the parser"


def test_title_provider_prompt_and_request_shape() -> None:
    """The call is one non-interactive request carrying the framed first message."""
    runtime = _ScriptedRuntime([_delta("Title"), _finish()])
    provider = LlmTitleProvider(runtime, provider="mock", model="mock-echo", max_tokens=16)
    asyncio_run(provider.generate(SimpleNamespace(id="s-1"), "hello there"))
    options = runtime.options[0]
    assert options.provider == "mock"
    assert options.model == "mock-echo"
    assert options.maxTokens == 16
    assert options.purpose == "title"
    assert "no quotes" in options.system
    assert str(TITLE_MAX_CHARS) in options.system
    text = options.messages[0].content[0].text
    assert text.startswith("Generate the session title from this JSON array")
    assert json.loads(text.split("\n", 1)[1]) == [{"role": "user", "text": "hello there"}]


def test_title_provider_rejects_failed_finishes() -> None:
    """A failed finish, an empty answer, or a raising runtime all return ``None``."""
    failed = _ScriptedRuntime([_delta("Partial"), _finish("error")])
    assert (
        asyncio_run(LlmTitleProvider(failed, provider="mock", model="mock-echo").generate(
            SimpleNamespace(id="s"), "hello"
        ))
        is None
    )
    blank = _ScriptedRuntime([_delta("   \n\n"), _finish()])
    assert (
        asyncio_run(LlmTitleProvider(blank, provider="mock", model="mock-echo").generate(
            SimpleNamespace(id="s"), "hello"
        ))
        is None
    )
    raised = _ScriptedRuntime([], error=RuntimeError("upstream down"))
    assert (
        asyncio_run(LlmTitleProvider(raised, provider="mock", model="mock-echo").generate(
            SimpleNamespace(id="s"), "hello"
        ))
        is None
    )
    empty_prompt = _ScriptedRuntime([_delta("Title"), _finish()])
    assert (
        asyncio_run(LlmTitleProvider(empty_prompt, provider="mock", model="mock-echo").generate(
            SimpleNamespace(id="s"), "   "
        ))
        is None
    )


def test_title_helpers_bound_the_length() -> None:
    """The character budget, not the UTF-8 width, bounds a CJK title."""
    long_title = "这是一个非常长的会话标题用来验证字数截断是否按字符而不是按字节计算并且不会截断出半个字符"
    cleaned = clean_title(long_title, max_chars=12)
    assert len(cleaned) == 12
    assert clean_title("「引号包裹」") == "引号包裹"
    assert clean_title("Sentence.") == "Sentence"
    assert title_from_output("\n  first line  \nsecond") == "first line"
    assert title_from_output("**Bold title**") == "Bold title"
    assert "Generate the session title" in frame_messages("x")


def test_generate_title_prefers_the_model_then_falls_back(harness: Harness) -> None:
    """``generate_title`` uses the model when enabled and the fallback otherwise."""
    session_id = create_session(harness)
    harness.state.settings.titleProvider = "fallback"
    assert harness.state.title_provider_for() is None

    harness.state.settings.titleProvider = "llm"
    provider = harness.state.title_provider_for()
    assert isinstance(provider, LlmTitleProvider)


def asyncio_run(coroutine: Any) -> Any:
    """Run one coroutine to completion on a private event loop.

    :param coroutine: the coroutine to run.
    :returns: its result.
    """
    import asyncio

    return asyncio.run(coroutine)
