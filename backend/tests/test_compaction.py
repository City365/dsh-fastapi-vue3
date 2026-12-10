"""Behavior checks for the compaction engine and the tool-result pruner.

The token meter is another worker's module, so the fakes here implement the
documented ``measure`` / ``estimate_message`` / ``context_pressure`` signatures
and nothing else. Everything else — the session log, the surface fold, the
transaction — is the real code.

Coverage maps to ``docs/05-COMPACTION-AND-USAGE.md`` §6 items 3–8 and 10.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dsh.contracts.brand import SESSION_FORMAT_VERSION  # noqa: E402
from dsh.contracts.errors import HarnessError  # noqa: E402
from dsh.contracts.events import (  # noqa: E402
    CompactionStartData,
    EpochHeader,
    RequestHeaderData,
    ToolCallData,
    ToolResultData,
    dumps_event,
    parse_event,
)
from dsh.contracts.llm import (  # noqa: E402
    BlockEndChunk,
    BlockStartChunk,
    FinishChunk,
    LlmCallConfig,
    LlmModelContext,
    LlmResolvedModelInfo,
    StopFinishReason,
    TextDeltaChunk,
    TokenUsage,
    ToolSchema,
    UsageChunk,
)
from dsh.contracts.messages import (  # noqa: E402
    TextBlock,
    ToolCallBlock,
    create_assistant_message,
    create_system_message,
    create_tool_result_message,
    create_user_message,
    extract_text_content,
)
from dsh.core.session import Session, build_session_header  # noqa: E402
from dsh.core.surface import is_surface_eligible  # noqa: E402
from dsh.compaction.checkpoint import frame_summary, is_compact_checkpoint_source  # noqa: E402
from dsh.compaction.config import (  # noqa: E402
    ResolvedTargetPolicy,
    TargetPressureConfigError,
    resolve_compact_spec,
    resolve_config,
    resolve_target_policy,
)
from dsh.compaction.engine import BasicCompactionEngine  # noqa: E402
from dsh.compaction.region import (  # noqa: E402
    compact_surface_region,
    inspect_compaction_entry_state,
    select_compactable_range,
)
from dsh.compaction.tool_result_pruner import PruneConfig, ToolResultPruner  # noqa: E402
from dsh.compaction.types import (  # noqa: E402
    CompactionResult,
    ManualCompactionError,
    RegionDependencies,
    SummaryResult,
)

TARGET = {"provider": "deepseek", "model": "deepseek-chat"}


# ---------------------------------------------------------------------------
# Token-meter stand-in (docs/05 §1.2–§1.3 signatures)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Node:
    """One priced surface node."""

    seq: int
    tokens: int
    heuristic_tokens: int


@dataclass(frozen=True)
class _Measurement:
    """One whole-session measurement."""

    log_revision: int
    baseline_kind: str
    baseline_tokens: int
    surface_delta_tokens: int
    total_tokens: int
    surface_tokens: int
    nodes: tuple[_Node, ...]


@dataclass(frozen=True)
class _Pressure:
    """One context-pressure reading."""

    pressure_tokens: int | None
    context_window: int | None


def _price(text: str) -> int:
    """Price one text body with the documented fixed heuristic.

    :param text: text to price.
    :returns: ``ceil(len/4) + 4``.
    """
    return math.ceil(len(text) / 4) + 4


class FakeMeter:
    """Deterministic meter over the real session surface.

    :param checkpoint_tokens: forced price for a framed checkpoint message, used
        to make a summary "not smaller" than the span it replaces.
    :param context_window: reported context capacity.
    """

    def __init__(self, *, checkpoint_tokens: int | None = None, context_window: int | None = None) -> None:
        self.checkpoint_tokens = checkpoint_tokens
        self.context_window = context_window
        self.measurings = 0

    def estimate_message(self, message: Any) -> int:
        """Price one message, forcing the checkpoint price when configured.

        :param message: message to price.
        :returns: estimated tokens.
        """
        if self.checkpoint_tokens is not None and is_compact_checkpoint_source(
            getattr(message, "source", None)
        ):
            return self.checkpoint_tokens
        return _price(extract_text_content(list(message.content)))

    def measure(self, session: Session, request_header: Any = None) -> _Measurement:
        """Measure the current surface of one session.

        :param session: session to measure.
        :param request_header: header in force, when the caller has one.
        :returns: the measurement.
        """
        self.measurings += 1
        nodes: list[_Node] = []
        for seq in session.surface.nodes:
            message = session.derive_event_message(session.event_at(seq))
            price = 0 if message is None else self.estimate_message(message)
            nodes.append(_Node(seq=seq, tokens=price, heuristic_tokens=price))
        surface = sum(node.tokens for node in nodes)
        return _Measurement(
            log_revision=session.last_seq + 1,
            baseline_kind="estimated",
            baseline_tokens=0,
            surface_delta_tokens=0,
            total_tokens=surface,
            surface_tokens=surface,
            nodes=tuple(nodes),
        )

    def context_pressure(self, session: Session) -> _Pressure:
        """Report the latest provider pressure and capacity.

        :param session: session to inspect.
        :returns: the pressure reading.
        """
        return _Pressure(pressure_tokens=None, context_window=self.context_window)


@dataclass
class FakeInbox:
    """Inbox double reporting whether queued work remains."""

    pending: bool = False

    @property
    def has_pending(self) -> bool:
        """Whether queued input remains.

        :returns: the configured flag.
        """
        return self.pending


@dataclass
class FakeAgent:
    """Minimal agent context compaction needs."""

    session: Session
    status: str = "idle"
    inbox: FakeInbox = field(default_factory=FakeInbox)
    options: dict[str, str] = field(default_factory=lambda: dict(TARGET))


class FakeRuntime:
    """Model runtime double producing one text summary.

    :param text: summary text the stream emits.
    :param context_window: capacity reported for every route, when set.
    """

    def __init__(self, text: str = "CONDENSED", *, context_window: int | None = 128_000) -> None:
        self.text = text
        self.context_window = context_window
        self.requests: list[Any] = []

    async def stream(self, options: Any) -> Any:
        """Stream one scripted summary response.

        :param options: the assembled summarization request.
        :returns: the chunk stream.
        """
        self.requests.append(options)
        yield BlockStartChunk(index=0, blockType="text")
        yield TextDeltaChunk(index=0, text=self.text)
        yield BlockEndChunk(index=0, block=TextBlock(text=self.text))
        yield UsageChunk(usage=TokenUsage(inputTokens=120, outputTokens=8))
        yield FinishChunk(reason=StopFinishReason())

    def resolve_model(self, provider: str, model: str) -> Any:
        """Report adapter metadata for one route.

        :param provider: provider route.
        :param model: model id.
        :returns: the resolved model info.
        """
        return LlmResolvedModelInfo(
            provider=provider,
            id=model,
            name=model,
            context=None if self.context_window is None else LlmModelContext(contextWindow=self.context_window),
            defaultMaxTokens=1_024,
        )


# ---------------------------------------------------------------------------
# Scenario
# ---------------------------------------------------------------------------


def _scenario() -> Session:
    """Build a session whose surface is ``[system, user, call, result, answer]``.

    :returns: the session with a durable request header.
    """
    session = Session(build_session_header("s-compaction", {"cwd": "D:/work"}))
    session.append(
        "system/message",
        {
            "turn": 0,
            "step": 0,
            "message": create_system_message("SYSTEM PROMPT").model_dump(mode="json", exclude_none=True),
        },
        surface_op="append",
    )
    session.append("request/header", RequestHeaderData(
        header=EpochHeader(
            config=LlmCallConfig(provider="deepseek", model="deepseek-chat", maxTokens=1024).model_dump(
                mode="json", exclude_none=True
            ),
            tools=[ToolSchema(name="read", description="read a file", parameters={"type": "object"})],
        ),
        reason="initial",
    ))
    session.append("turn/start", {"turn": 1})
    session.append(
        "user/message",
        create_user_message([TextBlock(text="please inspect the file")]),
        surface_op="append",
    )
    assistant = session.append(
        "assistant/message",
        {
            "turn": 1,
            "step": 1,
            "message": create_assistant_message(
                [ToolCallBlock(id="call-1", name="read", arguments='{"path":"a.txt"}')],
                "deepseek",
                "deepseek-chat",
            ).model_dump(mode="json", exclude_none=True),
        },
        surface_op="append",
    )
    session.append("tool/call", ToolCallData(turn=1, step=1, callId="call-1", name="read", arguments='{"path":"a.txt"}'))
    session.append(
        "tool/result",
        ToolResultData(
            turn=1,
            step=1,
            message=create_tool_result_message("call-1", [TextBlock(text="line one\nline two")], False),
        ),
        surface_op="append",
        source_event_seqs=[assistant.seq],
    )
    session.append(
        "assistant/message",
        {
            "turn": 1,
            "step": 1,
            "message": create_assistant_message([TextBlock(text="the file says hi")], "deepseek", "deepseek-chat").model_dump(
                mode="json", exclude_none=True
            ),
        },
        surface_op="append",
    )
    return session


def _deps(meter: FakeMeter, *, summary_text: str = "CONDENSED", failure: BaseException | None = None) -> RegionDependencies:
    """Build transaction collaborators over one meter.

    :param meter: the meter to price with.
    :param summary_text: text the fake summarizer returns.
    :param failure: failure the fake summarizer raises instead.
    :returns: the transaction dependencies.
    """

    async def summarize(input_: Any, agent: Any, signal: Any = None) -> SummaryResult:
        if failure is not None:
            raise failure
        return SummaryResult(
            summary=[TextBlock(text=summary_text)],
            raw_output=[TextBlock(text=summary_text)],
            llm_stream_call=True,
            provider="deepseek",
            model="deepseek-chat",
            max_tokens=1024,
        )

    return RegionDependencies(meter=meter, summarize=summarize)


# ---------------------------------------------------------------------------
# §6.3 — resolve_compact_spec failure paths
# ---------------------------------------------------------------------------


def _policy(**overrides: Any) -> ResolvedTargetPolicy:
    """Build a target policy with overrides applied.

    :param overrides: field overrides.
    :returns: the policy.
    """
    base = ResolvedTargetPolicy(
        target=dict(TARGET),
        thresholdRatio=0.8,
        headroomTokens=1_000,
        retainRatio=0.16,
        maxTokens=1_024,
    )
    return ResolvedTargetPolicy(**{**base.__dict__, **overrides})


def test_resolve_compact_spec_rejects_non_positive_window() -> None:
    """A context window that is not a positive integer fails loudly."""
    with pytest.raises(TargetPressureConfigError) as caught:
        resolve_compact_spec(_policy(), 0, 1_024)
    assert caught.value.target_key == "deepseek/deepseek-chat"
    assert "positive integer" in str(caught.value)


def test_resolve_compact_spec_rejects_negative_reservation() -> None:
    """A negative completion reservation fails loudly."""
    with pytest.raises(TargetPressureConfigError) as caught:
        resolve_compact_spec(_policy(), 128_000, -1)
    assert "non-negative integer" in str(caught.value)


def test_resolve_compact_spec_rejects_exhausted_message_budget() -> None:
    """Reserving the whole window leaves no message budget."""
    with pytest.raises(TargetPressureConfigError) as caught:
        resolve_compact_spec(_policy(), 1_024, 1_024)
    assert "no message budget" in str(caught.value)


def test_resolve_compact_spec_rejects_exhausted_pressure_budget() -> None:
    """Reservation plus headroom larger than the window leaves no pressure budget."""
    with pytest.raises(TargetPressureConfigError) as caught:
        resolve_compact_spec(_policy(headroomTokens=2_000), 2_000, 1_000)
    assert "no pressure budget" in str(caught.value)


def test_resolve_compact_spec_rejects_retain_at_or_above_threshold() -> None:
    """An explicit retention at or above the threshold cannot compact anything."""
    with pytest.raises(TargetPressureConfigError) as caught:
        resolve_compact_spec(_policy(retainRatio=None, retainTokens=110_000), 128_000, 1_024)
    assert "must be less than threshold tokens" in str(caught.value)


def test_resolve_compact_spec_arithmetic() -> None:
    """The budgets follow the documented formula exactly."""
    spec = resolve_compact_spec(_policy(), 128_000, 8_000)
    message_budget = 128_000 - 8_000
    pressure_budget = message_budget - 1_000
    assert spec.thresholdTokens == math.floor(min(128_000 * 0.8, pressure_budget))
    assert spec.retainTokens == math.floor(message_budget * 0.16)
    assert spec.retainTokens < spec.thresholdTokens


# ---------------------------------------------------------------------------
# §6.4 — range selection
# ---------------------------------------------------------------------------


def _measurement(session: Session, prices: list[int]) -> _Measurement:
    """Build a measurement with explicit per-node prices.

    :param session: session whose surface supplies the sequences.
    :param prices: token price per surface node, in surface order.
    :returns: the measurement.
    """
    nodes = tuple(
        _Node(seq=seq, tokens=price, heuristic_tokens=price)
        for seq, price in zip(session.surface.nodes, prices)
    )
    return _Measurement(
        log_revision=session.last_seq + 1,
        baseline_kind="estimated",
        baseline_tokens=0,
        surface_delta_tokens=0,
        total_tokens=sum(prices),
        surface_tokens=sum(prices),
        nodes=nodes,
    )


def test_select_compactable_range_skips_the_system_head() -> None:
    """A system head at node 0 is never inside the selected range."""
    session = _scenario()
    nodes = session.surface.nodes
    measurement = _measurement(session, [5, 10, 20, 15, 8])

    selected = select_compactable_range(session, measurement, 0)

    assert selected == (nodes[1], nodes[3]), "retain=0 keeps the tail node and backs off to a balanced cut"
    assert selected[0] != nodes[0]


def test_select_compactable_range_walks_back_past_a_split_pair() -> None:
    """A cut that would split a tool-call/result pair moves back one node."""
    session = _scenario()
    nodes = session.surface.nodes
    measurement = _measurement(session, [5, 10, 20, 15, 8])

    selected = select_compactable_range(session, measurement, 20)

    # Accumulating from the tail stops on the tool/result node, whose leading cut
    # is unbalanced (the assistant call is still open there), so the range ends
    # one node earlier.
    assert selected == (nodes[1], nodes[1])
    assert selected[1] == nodes[1], "the range must not end on a tool/result that would split the pair"


def test_select_compactable_range_returns_none_when_everything_is_retained() -> None:
    """A retention budget that reaches the first compactable node selects nothing."""
    session = _scenario()
    measurement = _measurement(session, [5, 10, 20, 15, 8])

    assert select_compactable_range(session, measurement, 10_000) is None


def test_select_compactable_range_starts_at_node_zero_without_a_system_head() -> None:
    """Without a system head the range may start at the first surface node."""
    session = Session(build_session_header("s-no-system"))
    session.append("user/message", create_user_message([TextBlock(text="hello")]), surface_op="append")
    session.append(
        "assistant/message",
        {
            "turn": 1,
            "step": 1,
            "message": create_assistant_message([TextBlock(text="hi")], "deepseek", "deepseek-chat").model_dump(
                mode="json", exclude_none=True
            ),
        },
        surface_op="append",
    )
    nodes = session.surface.nodes
    measurement = _measurement(session, [10, 10])

    assert select_compactable_range(session, measurement, 0) == (nodes[0], nodes[0])


def test_select_compactable_range_rejects_a_mismatched_measurement() -> None:
    """A measurement priced for another surface is refused, never guessed."""
    session = _scenario()
    measurement = _measurement(session, [5, 10, 20, 15, 8])
    session.append(
        "assistant/message",
        {
            "turn": 2,
            "step": 1,
            "message": create_assistant_message([TextBlock(text="more")], "deepseek", "deepseek-chat").model_dump(
                mode="json", exclude_none=True
            ),
        },
        surface_op="append",
    )
    with pytest.raises(ValueError, match="does not match the current session surface"):
        select_compactable_range(session, measurement, 0)


# ---------------------------------------------------------------------------
# §6.5 — successful transaction shape
# ---------------------------------------------------------------------------


async def test_compaction_transaction_shape() -> None:
    """The success path appends start, summary, replacement, end in that order."""
    session = _scenario()
    meter = FakeMeter(checkpoint_tokens=10)
    agent = FakeAgent(session=session)
    nodes = session.surface.nodes
    start, end = nodes[1], nodes[-1]
    expected_shadow_price = sum(node.heuristic_tokens for node in meter.measure(session).nodes[1:])

    result = await compact_surface_region(
        _deps(meter),
        session,
        start,
        end,
        agent,
        owner="current-turn",
        stability="whole-surface",
        source_command_id="cmd-1",
    )

    appended = session.events[-4:]
    assert [event.type for event in appended] == [
        "compaction/start",
        "compaction/summary",
        "user/message",
        "compaction/end",
    ]
    start_event, summary_event, replacement, end_event = appended

    assert isinstance(result, CompactionResult)
    assert result.start_seq == start_event.seq
    assert result.summary_seq == summary_event.seq
    assert result.end_seq == end_event.seq
    assert result.shadowed_seqs == list(nodes[1:])
    assert result.shadowed_range == {"start": start, "end": end}

    assert start_event.data.compactionId == result.compaction_id
    assert start_event.data.turn == 1, "an automatic bracket is owned by the open turn"
    assert start_event.data.sourceCommandId == "cmd-1"
    assert "surfaceOp" not in dumps_event(start_event)

    assert summary_event.data.shadowedRange == {"start": start, "end": end}
    assert summary_event.data.shadowedSeqs == list(nodes[1:])
    assert summary_event.data.shadowedTokenCount == expected_shadow_price
    assert summary_event.data.provider == "deepseek"
    assert summary_event.data.model == "deepseek-chat"
    assert summary_event.data.llmStreamCall is True
    assert summary_event.data.rawOutput == [{"type": "text", "text": "CONDENSED"}]
    assert "surfaceOp" not in dumps_event(summary_event)

    assert replacement.surfaceOp.op == "replace"
    assert (replacement.surfaceOp.startSeq, replacement.surfaceOp.endSeq) == (start, end)
    assert list(replacement.sourceEventSeqs) == [
        start_event.seq,
        summary_event.seq,
        *nodes[1:],
    ]
    assert is_compact_checkpoint_source(replacement.data.source)
    assert replacement.data.source.compactionId == result.compaction_id

    assert end_event.data.error is None

    assert session.surface.nodes == [nodes[0], replacement.seq]
    assert session.surface.replace_generation == 1
    derived = session.derive_messages()
    assert [message.role for message in derived] == ["system", "user"]
    assert derived[1].source.kind == "compact-checkpoint"
    assert "CONDENSED" in extract_text_content(derived[1].content)
    assert inspect_compaction_entry_state(session).unmatched_compaction_start is None


# ---------------------------------------------------------------------------
# §6.6 — a summary that is not smaller must not touch the surface
# ---------------------------------------------------------------------------


async def test_summary_not_smaller_leaves_the_surface_untouched() -> None:
    """A framed summary at least as large as the span fails before any replacement."""
    session = _scenario()
    nodes = session.surface.nodes
    meter = FakeMeter(checkpoint_tokens=10_000)
    before_events = len(session.events)
    messages_before = session.derive_messages()

    with pytest.raises(HarnessError, match="not smaller than the shadowed content"):
        await compact_surface_region(
            _deps(meter),
            session,
            nodes[1],
            nodes[-1],
            FakeAgent(session=session),
            owner="current-turn",
            stability="whole-surface",
        )

    appended = session.events[before_events:]
    assert [event.type for event in appended] == ["compaction/start", "compaction/end"]
    assert appended[-1].data.error is not None
    assert "not smaller than the shadowed content" in appended[-1].data.error
    assert appended[-1].data.error.startswith("summary is not smaller"), "the recorded text is the error chain"
    assert session.surface.nodes == nodes, "the surface must be untouched"
    assert [message.model_dump() for message in session.derive_messages()] == [
        message.model_dump() for message in messages_before
    ]
    assert not any(getattr(event, "surfaceOp", "append") != "append" for event in session.events)


# ---------------------------------------------------------------------------
# §6.7 — an unmatched start holds the lock
# ---------------------------------------------------------------------------


async def test_unmatched_start_reports_busy() -> None:
    """A crashed transaction's marker blocks the next compaction."""
    session = _scenario()
    session.append("compaction/start", CompactionStartData(compactionId="c-crashed", turn=None))
    nodes = session.surface.nodes
    meter = FakeMeter()

    with pytest.raises(ManualCompactionError) as caught:
        await compact_surface_region(
            _deps(meter),
            session,
            nodes[1],
            nodes[-1],
            FakeAgent(session=session),
            owner=None,
            stability="selected-span",
        )
    assert caught.value.code == "busy"
    assert "compaction already in progress" in str(caught.value)


async def test_manual_compaction_requires_an_idle_agent() -> None:
    """A busy agent is a classified manual failure, not an unclassified crash."""
    session = _scenario()
    engine = BasicCompactionEngine(meter=FakeMeter(), runtime=None)
    busy = FakeAgent(session=session, status="running")

    with pytest.raises(ManualCompactionError) as caught:
        await engine.compact_now(busy)
    assert caught.value.code == "busy"

    queued = FakeAgent(session=session, status="idle", inbox=FakeInbox(pending=True))
    with pytest.raises(ManualCompactionError):
        await engine.compact_now(queued)


async def test_manual_compaction_rejects_an_open_turn() -> None:
    """An idle agent whose log still has an open turn reports busy."""
    session = _scenario()
    nodes = session.surface.nodes
    engine = BasicCompactionEngine(meter=FakeMeter(), runtime=None)

    with pytest.raises(ManualCompactionError) as caught:
        await engine.compact_now(FakeAgent(session=session))
    assert caught.value.code == "busy"
    assert "open turn" in str(caught.value)
    assert session.surface.nodes == nodes


async def test_manual_compaction_compacts_an_idle_session() -> None:
    """An idle session with a closed turn compacts through a standalone bracket."""
    session = _scenario()
    session.append("turn/end", {"turn": 1, "reason": {"kind": "completed"}})
    flushes: list[str] = []

    async def flush(target: Session) -> None:
        flushes.append(target.id)

    meter = FakeMeter(checkpoint_tokens=10)
    runtime = FakeRuntime()
    engine = BasicCompactionEngine(meter=meter, runtime=runtime, flush=flush)
    nodes = session.surface.nodes

    result = await engine.compact_now(FakeAgent(session=session), source_command_id="cmd-9")

    assert result is not None
    start_event = session.events[result.start_seq]
    end_event = session.events[result.end_seq]
    assert start_event.type == "compaction/start"
    assert start_event.data.turn is None, "a manual bracket is standalone"
    assert start_event.data.sourceCommandId == "cmd-9"
    assert end_event.data.error is None
    assert flushes == [session.id]
    assert session.surface.nodes[:1] == [nodes[0]]
    assert session.surface.nodes[-1] == nodes[-1], "the retained tail node is untouched"

    # The summarization call replayed the conversation prefix plus the instruction.
    request = runtime.requests[0]
    assert request.purpose == "compaction"
    assert extract_text_content([request.messages[-1].content[0]]).startswith(
        "You are now acting as a compaction engine"
    )
    assert request.tools and request.tools[0].name == "read"
    assert summary_provider_of(session, result) == "deepseek"


def summary_provider_of(session: Session, result: CompactionResult) -> str:
    """Read the provider recorded on one landed summary event.

    :param session: session holding the log.
    :param result: the compaction result naming the summary sequence.
    :returns: the provider recorded on that event.
    """
    return session.events[result.summary_seq].data.provider


def test_tool_history_lists_surface_tool_activity() -> None:
    """``tool_activity()`` lists call/result pairs; ``tool_history()`` matches 0.2.2-rc.5 ToolHistory."""
    session = _scenario()

    activity = session.tool_activity()
    assert [entry["kind"] for entry in activity] == ["call", "result"]
    assert activity[0]["callId"] == "call-1"
    assert activity[0]["name"] == "read"
    assert activity[1]["callId"] == "call-1"
    assert activity[1]["isError"] is False

    history = session.tool_history()
    assert hasattr(history, "tools") and hasattr(history, "updates")
    assert isinstance(history.tools, list) and isinstance(history.updates, list)


def test_context_report_shape() -> None:
    """The context report prices the surface and reports unavailable budgets honestly."""
    session = _scenario()
    header = session.request_header()
    assert header is not None
    meter = FakeMeter(context_window=128_000)
    engine = BasicCompactionEngine(meter=meter, runtime=None)

    report = engine.context_report(session)

    assert report["logRevision"] == session.last_seq + 1
    assert report["contextWindow"] == 128_000
    assert report["surfaceTokens"] == sum(node["tokens"] for node in report["nodes"])
    assert [node["seq"] for node in report["nodes"]] == session.surface.nodes
    assert report["baseline"]["kind"] == "estimated"
    assert report["thresholdTokens"] is not None and report["retainTokens"] is not None
    assert report["breakdown"]["system"] > 0
    assert report["breakdown"]["toolResults"] > 0
    assert report["breakdown"]["messages"] > 0
    assert report["breakdown"]["tools"] >= 0


# ---------------------------------------------------------------------------
# Real token meter: the region code consumes its measurement shape directly
# ---------------------------------------------------------------------------


def _long_conversation(turns: int = 6) -> Session:
    """Build a session long enough that a framed summary is genuinely smaller.

    :param turns: how many user/assistant pairs to append.
    :returns: the session.
    """
    session = Session(build_session_header("s-long", {"cwd": "D:/work"}))
    session.append(
        "system/message",
        {"turn": 0, "step": 0, "message": create_system_message("SYSTEM PROMPT").model_dump(mode="json", exclude_none=True)},
        surface_op="append",
    )
    for index in range(turns):
        session.append(
            "user/message",
            create_user_message([TextBlock(text=f"question {index}: " + "detail " * 80)]),
            surface_op="append",
        )
        session.append(
            "assistant/message",
            {
                "turn": 1,
                "step": 1,
                "message": create_assistant_message(
                    [TextBlock(text=f"answer {index}: " + "explanation " * 80)],
                    "deepseek",
                    "deepseek-chat",
                ).model_dump(mode="json", exclude_none=True),
            },
            surface_op="append",
        )
    return session


async def test_transaction_against_the_real_token_meter() -> None:
    """The transaction prices, selects, and shrinks through the installed meter."""
    from dsh.llm.token_meter import TokenMeter

    session = _long_conversation()
    meter = TokenMeter()
    nodes = session.surface.nodes
    before_total = meter.measure(session).total_tokens

    selected = select_compactable_range(session, meter.measure(session), 0)
    assert selected is not None and selected[0] == nodes[1], "the system head stays outside the range"

    result = await compact_surface_region(
        _deps(meter),
        session,
        selected[0],
        selected[1],
        FakeAgent(session=session),
        owner=None,
        stability="whole-surface",
    )

    assert result.shadowed_token_count > 0
    assert result.shadowed_seqs == list(nodes[1 : 1 + len(result.shadowed_seqs)])
    assert session.surface.replace_generation == 1
    after = meter.measure(session)
    assert after.total_tokens < before_total, "the compacted surface must be cheaper than the original one"
    derived = session.derive_messages()
    assert [message.role for message in derived] == ["system", "user", "assistant"]
    assert derived[1].source.kind == "compact-checkpoint"


# ---------------------------------------------------------------------------
# §6.8 — the pruner only changes the projection
# ---------------------------------------------------------------------------


def _prune_scenario(result_count: int = 6, lines: int = 200) -> Session:
    """Build a session holding several large tool results.

    :param result_count: how many tool results to append.
    :param lines: how many lines each result body has.
    :returns: the session.
    """
    session = Session(build_session_header("s-prune", {"cwd": "D:/work"}))
    session.append(
        "system/message",
        {"turn": 0, "step": 0, "message": create_system_message("SYSTEM").model_dump(mode="json", exclude_none=True)},
        surface_op="append",
    )
    for index in range(result_count):
        call_id = f"call-{index}"
        session.append("tool/call", ToolCallData(turn=1, step=1, callId=call_id, name="bash", arguments="{}"))
        body = "\n".join(f"result {index} line {line}" for line in range(lines))
        session.append(
            "tool/result",
            ToolResultData(
                turn=1,
                step=1,
                message=create_tool_result_message(call_id, [TextBlock(text=body)], False),
            ),
            surface_op="append",
            source_event_seqs=[session.last_seq],
        )
    return session


def test_pruner_only_changes_the_projection() -> None:
    """Every original tool result stays byte-identical in the log."""
    session = _prune_scenario()
    original_seqs = [
        seq for seq in session.surface.nodes if session.event_at(seq).type == "tool/result"
    ]
    originals = {seq: session.event_at(seq).data.message.content[0].text for seq in original_seqs}
    pruner = ToolResultPruner(FakeMeter(), config=PruneConfig(thresholdChars=400, headChars=150, tailChars=100))

    result = pruner.prune_session(session)

    assert result.charsRemoved > 0
    assert len(result.pruned) == len(original_seqs)
    for seq in original_seqs:
        assert session.event_at(seq).data.message.content[0].text == originals[seq]

    surface = session.surface.nodes
    pruned_nodes = [
        seq
        for seq in surface
        if seq not in original_seqs and session.event_at(seq).type == "tool/result"
    ]
    assert len(pruned_nodes) == len(original_seqs)

    for replacement_seq in pruned_nodes:
        pruner_event = session.event_at(replacement_seq - 1)
        assert pruner_event.type == "compaction/prune", "the shadow price lands immediately before its replacement"
        assert pruner_event.data.shadowedSeqs == [pruner_event.data.shadowedRange["start"]]
        assert pruner_event.data.shadowedTokenCount > 0
        replacement = session.event_at(replacement_seq)
        assert replacement.type == "tool/result"
        assert replacement.surfaceOp.op == "replace"
        assert list(replacement.sourceEventSeqs) == [pruner_event.data.shadowedSeqs[0]]
        text = replacement.data.message.content[0].text
        assert "[... tool result middle pruned ...]" in text
        assert text.splitlines()[0].startswith("result")
        assert replacement.data.message.id != "" and replacement.data.message.isError is False

    derived = [message for message in session.derive_messages() if message.role == "tool"]
    assert len(derived) == len(original_seqs)
    assert sum(1 for message in derived if "[... tool result middle pruned ...]" in extract_text_content(message.content)) == len(
        pruned_nodes
    )


def test_pruner_leaves_small_results_alone() -> None:
    """A result under the character budget is never rewritten."""
    session = _prune_scenario(result_count=2, lines=4)
    pruner = ToolResultPruner(FakeMeter(), config=PruneConfig(thresholdChars=10_000, headChars=4096, tailChars=1024))
    before = session.surface.nodes

    result = pruner.prune_session(session)
    assert result.charsRemoved == 0
    assert result.pruned == []
    assert session.surface.nodes == before


# ---------------------------------------------------------------------------
# Contract: the four events stay log-only
# ---------------------------------------------------------------------------


def test_compaction_events_are_log_only() -> None:
    """Compaction events never join the surface and the format version is unchanged."""
    assert SESSION_FORMAT_VERSION == 4
    for event_type in ("compaction/start", "compaction/summary", "compaction/end", "compaction/prune"):
        assert is_surface_eligible(event_type) is False

    session = _scenario()
    before = session.surface.nodes
    start = session.append("compaction/start", CompactionStartData(compactionId="c-1", turn=1))
    assert "surfaceOp" not in dumps_event(start)
    assert "sourceEventSeqs" not in dumps_event(start)
    assert session.surface.nodes == before

    raw = parse_event(dumps_event(start))
    assert raw.type == "compaction/start"
    assert raw.data.compactionId == "c-1"


def test_checkpoint_message_round_trips() -> None:
    """A framed checkpoint keeps its source kind and framing through the log."""
    session = _scenario()
    message = create_user_message(frame_summary([TextBlock(text="body")]))
    session.append("user/message", message, surface_op="append")
    event = session.last_event_of("user/message")

    raw = parse_event(dumps_event(event))
    text = extract_text_content(raw.data.content)
    assert text.startswith("This is an automatically generated checkpoint")
    assert "<compacted-summary>" in text and text.endswith("</compacted-summary>")


def test_context_report_caps_the_budgeted_window() -> None:
    """An operator ceiling lowers the reported capacity and every derived budget."""
    session = _scenario()
    runtime = FakeRuntime(context_window=1_048_576)
    capped = BasicCompactionEngine(meter=FakeMeter(), runtime=runtime, context_limit_tokens=524_288)
    report = capped.context_report(session)
    assert report["contextWindow"] == 524_288
    # 80% of the capped window, still capped by window - headroom.
    assert report["thresholdTokens"] == 419_430
    # Retention scales the message budget, so it must sit below both.
    assert 0 < report["retainTokens"] < report["thresholdTokens"]
    assert report["retainTokens"] <= int(524_288 * 0.16)

    uncapped = BasicCompactionEngine(meter=FakeMeter(), runtime=runtime)
    wide = uncapped.context_report(session)
    assert wide["contextWindow"] == 1_048_576
    assert wide["thresholdTokens"] == 838_860
    assert wide["thresholdTokens"] > report["thresholdTokens"]


def test_context_limit_never_raises_the_window() -> None:
    """A ceiling above the model's own window leaves the model's window intact."""
    session = _scenario()
    runtime = FakeRuntime(context_window=128_000)
    engine = BasicCompactionEngine(meter=FakeMeter(), runtime=runtime, context_limit_tokens=524_288)
    assert engine.context_report(session)["contextWindow"] == 128_000
