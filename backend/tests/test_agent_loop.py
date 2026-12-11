"""Behavior checks for the turn/step driver.

The fakes below implement the same signatures the real ``dsh.llm.runtime`` and
``dsh.tools`` services expose, so these tests exercise the driver's ordering
contract without depending on modules another worker owns.

``dsh.llm.stream_records`` is installed as a minimal stub only when the real
module is absent: the compression is another package's job, but the driver must
still store and expand a stream.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dsh.contracts.errors import SessionNotFoundError  # noqa: E402
from dsh.contracts.llm import (  # noqa: E402
    BlockEndChunk,
    BlockStartChunk,
    ErrorFinishReason,
    FinishChunk,
    LlmFailure,
    RawChunkRecord,
    ReasoningChunksRecord,
    ReasoningDeltaChunk,
    StopFinishReason,
    TextChunksRecord,
    TextDeltaChunk,
    TimedStreamChunk,
    TokenUsage,
    ToolCallDeltaChunk,
    ToolCallChunksRecord,
    ToolCallsFinishReason,
    ToolSchema,
    UsageChunk,
)
from dsh.contracts.messages import TextBlock, ToolCallBlock, create_user_message  # noqa: E402
from dsh.contracts.tools import ToolExecutionSuccess  # noqa: E402


def _install_stream_records_stub() -> None:
    """Install a minimal ``dsh.llm.stream_records`` when the real one is absent."""
    try:
        found = importlib.util.find_spec("dsh.llm.stream_records")
    except (ImportError, ModuleNotFoundError):
        found = None
    if found is not None:
        return

    package = sys.modules.get("dsh.llm")
    if package is None:
        package = types.ModuleType("dsh.llm")
        package.__path__ = []  # type: ignore[attr-defined]
        sys.modules["dsh.llm"] = package

    module = types.ModuleType("dsh.llm.stream_records")

    def accumulate(chunks: Sequence[TimedStreamChunk]) -> list[Any]:
        """Compress timed chunks into durable records.

        :param chunks: expanded timed chunks in stream order.
        :returns: compact records.
        """
        records: list[Any] = []
        index = 0
        while index < len(chunks):
            timed = chunks[index]
            chunk = timed.chunk
            if isinstance(chunk, (TextDeltaChunk, ReasoningDeltaChunk, ToolCallDeltaChunk)):
                run: list[Any] = [timed]
                cursor = index + 1
                while (
                    cursor < len(chunks)
                    and type(chunks[cursor].chunk) is type(chunk)
                    and chunks[cursor].chunk.index == chunk.index
                ):
                    run.append(chunks[cursor])
                    cursor += 1
                deltas = [entry.time - timed.time for entry in run]
                parts = [entry.chunk for entry in run]
                if isinstance(chunk, TextDeltaChunk):
                    records.append(
                        TextChunksRecord(time0=timed.time, index=chunk.index, dt=deltas, texts=[p.text for p in parts])
                    )
                elif isinstance(chunk, ReasoningDeltaChunk):
                    records.append(
                        ReasoningChunksRecord(
                            time0=timed.time, index=chunk.index, dt=deltas, texts=[p.text for p in parts]
                        )
                    )
                else:
                    records.append(
                        ToolCallChunksRecord(
                            time0=timed.time,
                            index=chunk.index,
                            id=chunk.id,
                            dt=deltas,
                            args=[p.argumentsDelta for p in parts],
                            name=chunk.name,
                        )
                    )
                index = cursor
                continue
            records.append(RawChunkRecord(time=timed.time, chunk=chunk))
            index += 1
        return records

    def expand(records: Sequence[Any]) -> list[TimedStreamChunk]:
        """Expand durable records back into timed chunks.

        :param records: compact records.
        :returns: the expanded chunk list.
        """
        chunks: list[TimedStreamChunk] = []
        for record in records:
            if isinstance(record, TextChunksRecord):
                for delta, text in zip(record.dt, record.texts):
                    chunks.append(
                        TimedStreamChunk(
                            time=record.time0 + delta, chunk=TextDeltaChunk(index=record.index, text=text)
                        )
                    )
            elif isinstance(record, ReasoningChunksRecord):
                for delta, text in zip(record.dt, record.texts):
                    chunks.append(
                        TimedStreamChunk(
                            time=record.time0 + delta, chunk=ReasoningDeltaChunk(index=record.index, text=text)
                        )
                    )
            elif isinstance(record, ToolCallChunksRecord):
                for delta, arguments in zip(record.dt, record.args):
                    chunks.append(
                        TimedStreamChunk(
                            time=record.time0 + delta,
                            chunk=ToolCallDeltaChunk(
                                index=record.index, id=record.id, argumentsDelta=arguments, name=record.name
                            ),
                        )
                    )
            else:
                chunks.append(TimedStreamChunk(time=record.time, chunk=record.chunk))
        return chunks

    module.accumulate = accumulate  # type: ignore[attr-defined]
    module.expand = expand  # type: ignore[attr-defined]
    sys.modules["dsh.llm.stream_records"] = module


_install_stream_records_stub()

from dsh.core.agent import Agent, AgentStatus, LoopConfig  # noqa: E402
from dsh.core.agent_loop import AgentLoop  # noqa: E402
from dsh.core.session import Session, build_session_header  # noqa: E402
from dsh.core.system_prompt import SystemPromptAssembler  # noqa: E402
from dsh.session.persistence_jsonl import JsonlSessionStore  # noqa: E402


# ---------------------------------------------------------------------------
# Fakes matching the real service signatures
# ---------------------------------------------------------------------------


class FakeLlm:
    """Model runtime double that replays one scripted chunk list per call."""

    def __init__(self, scripts: Sequence[Sequence[Any]]) -> None:
        self._scripts = list(scripts)
        self.requests: list[Any] = []

    async def stream(self, options: Any) -> AsyncIterator[Any]:
        """Replay the next scripted stream.

        :param options: the assembled request.
        :returns: the scripted chunks.
        """
        self.requests.append(options)
        script = self._scripts.pop(0) if len(self._scripts) > 1 else self._scripts[0]
        for chunk in script:
            yield chunk


class EndlessLlm:
    """Model runtime double that streams until the caller cancels."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def stream(self, options: Any) -> AsyncIterator[Any]:
        """Emit a text delta every few milliseconds.

        :param options: the assembled request.
        :returns: an endless chunk stream.
        """
        self.started.set()
        yield BlockStartChunk(index=0, blockType="text")
        for _ in range(1000):
            await asyncio.sleep(0.005)
            yield TextDeltaChunk(index=0, text="x")


class FakeRegistry:
    """Tool registry double exposing one schema."""

    def __init__(self, names: Sequence[str] = ("echo",)) -> None:
        self._names = list(names)

    def schemas(self) -> list[ToolSchema]:
        """Project the registered tools.

        :returns: one schema per registered tool name.
        """
        return [
            ToolSchema(name=name, description=f"run {name}", parameters={"type": "object", "properties": {}})
            for name in self._names
        ]

    def list(self) -> list[Any]:
        """List registered definitions.

        :returns: an empty list; the double carries names only.
        """
        return []

    def resolve(self, name: str) -> None:
        """Resolve one tool.

        :param name: tool name.
        :returns: always ``None``.
        """
        return None

    def register(self, tool: Any) -> Any:
        """Register one tool.

        :param tool: definition to add.
        :returns: a disposer that does nothing.
        """
        return lambda: None


class FakePipeline:
    """Tool pipeline double returning a text result per call."""

    def __init__(self, text: str = "tool output", *, fail: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self._text = text
        self._fail = fail

    async def execute(
        self,
        *,
        call_id: str,
        name: str,
        arguments: str,
        session_id: str,
        signal: Any = None,
    ) -> Any:
        """Record and answer one call.

        :param call_id: provider-issued call identity.
        :param name: resolved tool name.
        :param arguments: raw argument JSON.
        :param session_id: owning session.
        :param signal: cancellation event.
        :returns: a successful execution result.
        """
        self.calls.append({"call_id": call_id, "name": name, "arguments": arguments, "session_id": session_id})
        if self._fail:
            raise RuntimeError("boom")
        return ToolExecutionSuccess(content=[TextBlock(text=self._text)], value=self._text)


class FakeStore:
    """Minimal store double for :meth:`AgentLoop.agent_for`."""

    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}

    def get(self, session_id: str) -> Session:
        """Load one session.

        :param session_id: identity to load.
        :returns: the stored session.
        :raises SessionNotFoundError: when absent.
        """
        if session_id not in self.sessions:
            raise SessionNotFoundError(session_id)
        return self.sessions[session_id]


# ---------------------------------------------------------------------------
# Scripts
# ---------------------------------------------------------------------------


def text_script(text: str = "done") -> list[Any]:
    """Build a text-only stream script.

    :param text: text the assistant produces.
    :returns: the chunk list.
    """
    return [
        BlockStartChunk(index=0, blockType="text"),
        TextDeltaChunk(index=0, text=text),
        BlockEndChunk(index=0, block=TextBlock(text=text)),
        UsageChunk(usage=TokenUsage(inputTokens=11, outputTokens=3)),
        FinishChunk(reason=StopFinishReason()),
    ]


def tool_script(call_id: str = "call-1", name: str = "echo") -> list[Any]:
    """Build a stream script that requests one tool call.

    :param call_id: provider call identity.
    :param name: tool name to call.
    :returns: the chunk list.
    """
    return [
        BlockStartChunk(index=0, blockType="tool-call"),
        ToolCallDeltaChunk(index=0, id=call_id, name=name, argumentsDelta='{"text":'),
        ToolCallDeltaChunk(index=0, id=call_id, argumentsDelta='"hi"}'),
        BlockEndChunk(index=0, block=ToolCallBlock(id=call_id, name=name, arguments='{"text":"hi"}')),
        FinishChunk(reason=ToolCallsFinishReason()),
    ]


def _loop(scripts: Sequence[Sequence[Any]], pipeline: Any = None) -> tuple[AgentLoop, FakeStore]:
    """Build a loop over the scripted doubles.

    :param scripts: one chunk list per model call.
    :param pipeline: tool pipeline double; defaults to a successful one.
    :returns: the loop and its store double.
    """
    store = FakeStore()
    loop = AgentLoop(
        store=store,
        llm=FakeLlm(scripts),
        tools=FakeRegistry(),
        pipeline=pipeline or FakePipeline(),
        prompt=SystemPromptAssembler(cwd="D:/work"),
        config=LoopConfig(),
    )
    return loop, store


def _agent(scripts: Sequence[Sequence[Any]], pipeline: Any = None) -> Agent:
    """Build one agent over an empty session.

    :param scripts: one chunk list per model call.
    :param pipeline: tool pipeline double.
    :returns: the agent.
    """
    loop, _store = _loop(scripts, pipeline)
    session = Session(build_session_header("s-agent", {"cwd": "D:/work"}))
    return loop.create_agent(session)


def _types(session: Session) -> list[str]:
    """Read the logged event types in order.

    :param session: session whose log is read.
    :returns: event type tags.
    """
    return [event.type for event in session.events]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_text_turn_writes_the_documented_sequence() -> None:
    """One text turn logs the full bracket in order and derives the transcript."""
    agent = _agent([text_script("hello")])
    frames: list[dict[str, Any]] = []
    agent.subscribe(frames.append)
    agent.enqueue(create_user_message([TextBlock(text="hi")]))

    await agent.run()

    assert _types(agent.session) == [
        "agent/inbox/spliced",
        "turn/start",
        "agent/inbox/spliced",
        "step/start",
        "system/message",
        "user/message",
        "request/header",
        "request/context",
        "assistant/message",
        "step/end",
        "turn/end",
    ]
    turn_end = agent.session.last_event_of("turn/end")
    assert turn_end.data.reason.kind == "completed"
    assert agent.status is AgentStatus.idle
    assert [frame["type"] for frame in frames].count("agent/assistant-stream") >= 3
    assert agent.session.head_system_text().startswith("You are a coding agent")

    derived = agent.session.derive_messages()
    assert [type(message).__name__ for message in derived] == [
        "SystemMessage",
        "UserMessage",
        "AssistantMessage",
    ]
    assert derived[2].content[0].text == "hello"

    assistant_event = agent.session.last_event_of("assistant/message")
    assert assistant_event.data.usage.inputTokens == 11
    assert assistant_event.data.stream, "assistant/message must carry its compacted stream"
    from dsh.core.agent import expand_stream

    assert len(expand_stream(assistant_event.data.stream)) == 5


async def test_second_turn_reuses_the_committed_system_prompt() -> None:
    """An unchanged assembly writes no second ``system/message``."""
    agent = _agent([text_script("one"), text_script("two")])
    agent.enqueue(create_user_message([TextBlock(text="first")]))
    await agent.run()
    agent.enqueue(create_user_message([TextBlock(text="second")]))
    await agent.run()

    assert _types(agent.session).count("system/message") == 1
    assert _types(agent.session).count("turn/start") == 2
    assert _types(agent.session).count("request/header") == 1
    assert [message.role for message in agent.session.derive_messages()] == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
    ]


async def test_tool_step_runs_another_step_with_cited_results() -> None:
    """A tool call keeps the turn open and its result cites the call sequence."""
    pipeline = FakePipeline("tool output")
    agent = _agent([tool_script(), text_script("finished")], pipeline)
    agent.enqueue(create_user_message([TextBlock(text="go")]))

    await agent.run()

    types = _types(agent.session)
    assert types == [
        "agent/inbox/spliced",
        "turn/start",
        "agent/inbox/spliced",
        "step/start",
        "system/message",
        "user/message",
        "request/header",
        "request/context",
        "assistant/message",
        "tool/call",
        "tool/result",
        "step/end",
        "step/start",
        "assistant/message",
        "step/end",
        "turn/end",
    ]
    call = agent.session.last_event_of("tool/call")
    result = agent.session.last_event_of("tool/result")
    assert result.seq == call.seq + 1
    assert list(result.sourceEventSeqs) == [call.seq]
    assert result.surfaceOp == "append"
    assert result.data.message.toolCallId == call.data.callId
    assert result.data.message.isError is False
    assert pipeline.calls[0]["name"] == "echo"
    assert pipeline.calls[0]["arguments"] == '{"text":"hi"}'

    assert agent.session.last_event_of("turn/end").data.reason.kind == "completed"
    assert [message.role for message in agent.session.derive_messages()] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


async def test_tool_failure_becomes_an_error_result() -> None:
    """A raising tool is recorded as a failed result, not a crashed turn."""
    agent = _agent([tool_script(), text_script("recovered")], FakePipeline(fail=True))
    agent.enqueue(create_user_message([TextBlock(text="go")]))

    await agent.run()

    result = agent.session.last_event_of("tool/result")
    assert result.data.message.isError is True
    assert result.data.error["code"] == "TOOL_ERROR"


async def test_cancel_writes_an_aborted_turn_end() -> None:
    """Cancellation settles the live turn with the aborted reason."""
    loop, _store = _loop([[TextDeltaChunk(index=0, text="ignored")]])
    loop.llm = EndlessLlm()  # type: ignore[assignment]
    session = Session(build_session_header("s-cancel", {"cwd": "D:/work"}))
    agent = loop.create_agent(session)
    frames: list[dict[str, Any]] = []
    agent.subscribe(frames.append)
    agent.enqueue(create_user_message([TextBlock(text="go")]))

    task = asyncio.create_task(agent.run())
    await asyncio.sleep(0.02)
    agent.cancel()
    await asyncio.wait_for(task, timeout=2)

    turn_end = session.last_event_of("turn/end")
    assert turn_end.data.reason.kind == "aborted"
    assert turn_end.data.reason.reason == {"kind": "user"}
    assert agent.inbox.has_pending is False
    assert agent.status is AgentStatus.cancelled


async def test_provider_failure_retries_then_ends_the_turn_with_an_error() -> None:
    """A failing stream retries inside the step, then closes the turn as error."""
    failure = LlmFailure(message="upstream down", code="LLM_ERROR", status=503)
    loop, _store = _loop(
        [
            [
                BlockStartChunk(index=0, blockType="text"),
                FinishChunk(reason=ErrorFinishReason(failure=failure)),
            ]
        ]
    )
    loop.config = LoopConfig(retry_limit=1)
    session = Session(build_session_header("s-error", {"cwd": "D:/work"}))
    agent = loop.create_agent(session)
    agent.enqueue(create_user_message([TextBlock(text="go")]))

    await agent.run()

    assert _types(session).count("assistant/attempt") == 2
    turn_end = session.last_event_of("turn/end")
    assert turn_end.data.reason.kind == "error"
    assert turn_end.data.reason.error.code == "LLM_ERROR"


async def test_agent_for_unknown_session_raises() -> None:
    """An unknown session id fails with the coded error instead of ``None``."""
    loop, store = _loop([text_script()])
    with pytest.raises(SessionNotFoundError):
        loop.agent_for("missing")

    session = Session(build_session_header("s-cached", {"cwd": "D:/work"}))
    store.sessions[session.id] = session
    first = loop.agent_for(session.id)
    assert loop.agent_for(session.id) is first


def test_status_frame_reports_turn_and_step() -> None:
    """The wire status frame reports idle before any run."""
    agent = _agent([text_script()])
    assert agent.status_frame() == {"turn": 0, "step": 0, "state": "idle"}


class RecordingHooks:
    """Compaction seam double recording when the driver calls it.

    :param recover: answer returned by :meth:`recover_overflow`.
    """

    def __init__(self, *, recover: bool = False) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self._recover = recover

    def _record(self, name: str, agent: Agent) -> None:
        """Record one hook call with the log tail it observed.

        :param name: hook name.
        :param agent: the agent the hook was called for.
        """
        events = agent.session.events
        self.calls.append((name, events[-1].type if events else None))

    async def before_step(self, agent: Agent, signal: Any = None) -> None:
        """Record the pre-step hook.

        :param agent: the agent about to open a step.
        :param signal: cancellation event.
        """
        self._record("before_step", agent)

    async def recover_overflow(self, agent: Agent, signal: Any = None) -> bool:
        """Record the overflow-recovery hook.

        :param agent: the agent whose step overflowed.
        :param signal: cancellation event.
        :returns: whether the driver should retry the step.
        """
        self._record("recover_overflow", agent)
        return self._recover

    def note_success(self, agent: Agent) -> None:
        """Record a committed assistant message.

        :param agent: the agent that committed one.
        """
        self._record("note_success", agent)

    def note_idle(self, agent: Agent) -> None:
        """Record the transition back to idle.

        :param agent: the agent that finished its run.
        """
        self._record("note_idle", agent)


async def test_compaction_hooks_run_at_their_boundaries() -> None:
    """The driver calls the seam between turn boundaries, not inside them."""
    agent = _agent([text_script("hello")])
    hooks = RecordingHooks()
    agent.compaction = hooks  # type: ignore[attr-defined]
    agent.enqueue(create_user_message([TextBlock(text="hi")]))

    await agent.run()

    assert hooks.calls == [
        ("before_step", "agent/inbox/spliced"),
        ("note_success", "assistant/message"),
        ("note_idle", "turn/end"),
    ]


async def test_overflow_recovery_retries_the_step() -> None:
    """A provider-confirmed overflow retries once the seam reports real progress."""
    failure = LlmFailure(message="too long", code="CONTEXT_WINDOW_EXCEEDED", status=400)
    loop, _store = _loop(
        [[BlockStartChunk(index=0, blockType="text"), FinishChunk(reason=ErrorFinishReason(failure=failure))], text_script("recovered")]
    )
    session = Session(build_session_header("s-overflow", {"cwd": "D:/work"}))
    agent = loop.create_agent(session)
    hooks = RecordingHooks(recover=True)
    agent.compaction = hooks  # type: ignore[attr-defined]
    agent.enqueue(create_user_message([TextBlock(text="go")]))

    await agent.run()

    assert [name for name, _ in hooks.calls].count("recover_overflow") == 1
    assert _types(session).count("assistant/attempt") == 1
    assert _types(session).count("assistant/message") == 1
    assert session.last_event_of("turn/end").data.reason.kind == "completed"


async def test_overflow_without_progress_does_not_retry() -> None:
    """Without a real reduction the seam refuses the retry and the turn errors."""
    failure = LlmFailure(message="too long", code="CONTEXT_WINDOW_EXCEEDED", status=400)
    loop, _store = _loop([[FinishChunk(reason=ErrorFinishReason(failure=failure))]])
    loop.config = LoopConfig(retry_limit=0)
    session = Session(build_session_header("s-overflow-2", {"cwd": "D:/work"}))
    agent = loop.create_agent(session)
    hooks = RecordingHooks(recover=False)
    agent.compaction = hooks  # type: ignore[attr-defined]
    agent.enqueue(create_user_message([TextBlock(text="go")]))

    await agent.run()

    assert [name for name, _ in hooks.calls].count("recover_overflow") == 1
    assert session.last_event_of("turn/end").data.reason.kind == "error"


async def test_jsonl_store_persists_a_whole_turn(tmp_path: Path) -> None:
    """A turn driven over a real store lands every event on disk."""
    store = JsonlSessionStore(tmp_path / "sessions")
    loop = AgentLoop(
        store=store,
        llm=FakeLlm([text_script("persisted")]),
        tools=FakeRegistry(),
        pipeline=FakePipeline(),
        prompt=SystemPromptAssembler(cwd=str(tmp_path)),
        config=LoopConfig(),
    )
    session = store.create(cwd=str(tmp_path), model="deepseek-chat")
    agent = loop.create_agent(session)
    agent.enqueue(create_user_message([TextBlock(text="hi")]))

    await agent.run()

    assert store.get(session.id) is session
    assert loop.agent_for(session.id) is agent
    exported = store.export_jsonl(session.id)
    lines = [json.loads(line) for line in exported.splitlines() if line]
    assert lines[0]["type"] == "session"
    assert lines[0]["version"] == 4
    assert lines[0]["id"] == session.id
    assert len(lines) == 1 + len(session.events) == 12
    assert '"assistant/message"' in exported
    store.close()


@pytest.mark.parametrize("stopped", [False, True])
async def test_reopen_preserves_queued_message_until_wake(tmp_path: Path, stopped: bool) -> None:
    def open_loop(store: JsonlSessionStore) -> AgentLoop:
        return AgentLoop(store=store, llm=FakeLlm([text_script("second"), text_script("wake")]),
                         tools=FakeRegistry(), pipeline=FakePipeline(),
                         prompt=SystemPromptAssembler(cwd=str(tmp_path)), config=LoopConfig())

    path = tmp_path / "sessions"
    store = JsonlSessionStore(path)
    session = store.create(cwd=str(tmp_path))
    agent = open_loop(store).create_agent(session)
    session.append("turn/start", {"turn": 1})
    queued = create_user_message([TextBlock(text="queued")])
    agent.enqueue(queued)
    if stopped:
        session.append("turn/end", {"turn": 1, "reason": {"kind": "aborted", "reason": {"kind": "user"}}})
    store.close()

    reopened = JsonlSessionStore(path)
    restored = open_loop(reopened).agent_for(session.id)
    assert restored.inbox.next_turn == [queued]
    assert restored.session.last_event_of("turn/end").data.reason.kind == ("aborted" if stopped else "interrupted")
    wake = create_user_message([TextBlock(text="wake")])
    restored.enqueue(wake)
    await restored.run()
    assert [e.data.id for e in restored.session.events if e.type == "user/message"] == [queued.id, wake.id]
    reopened.close()

    again = JsonlSessionStore(path)
    assert open_loop(again).agent_for(session.id).inbox.next_turn == []
    again.close()
