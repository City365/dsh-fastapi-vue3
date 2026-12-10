"""Token meter: estimator arithmetic, measurement baselines, and usage folding."""

from __future__ import annotations

import json

import pytest

from dsh.contracts.events import (
    AssistantAttemptData,
    AssistantMessageData,
    CompletedTurnEnd,
    EpochHeader,
    RequestHeaderData,
    StepEndData,
    StepStartData,
    SystemMessageData,
    TurnEndData,
    TurnStartData,
)
from dsh.contracts.llm import TokenUsage
from dsh.contracts.messages import (
    ImageAttachmentRef,
    ImageBlock,
    ReasoningBlock,
    TextBlock,
    ToolCallBlock,
    create_assistant_message,
    create_system_message,
    create_user_message,
)
from dsh.core.session import Session, SessionHeader
from dsh.llm.pricing import ModelPrice, cost_of, price_for
from dsh.llm.token_meter import (
    TokenMeter,
    estimate_content,
    estimate_message,
    estimate_structural_block,
    estimate_system_message,
    estimate_tools_tokens,
    session_usage,
    turn_usage,
    usage_tokens,
)
from dsh.llm.token_meter.meter import price_surface
from dsh.llm.token_meter.types import TokenSurfaceNode


def new_session() -> Session:
    """Provide an empty session.

    :returns: a session with a freshly minted identity.
    """
    return Session(SessionHeader(version=4, id="s-1", createdAt=0, cwd="."))


def open_turn(session: Session, turn: int = 0, *, header: bool = True) -> None:
    """Open one step and log the request envelope.

    :param session: session to append to.
    :param turn: turn index.
    :param header: whether to log a ``request/header`` for this step.
    """
    session.append("turn/start", TurnStartData(turn=turn))
    session.append("step/start", StepStartData(turn=turn, step=0))
    if header:
        session.append(
            "request/header",
            RequestHeaderData(header=EpochHeader(config={"provider": "deepseek", "model": "deepseek-chat"})),
        )


def settle(session: Session, text: str, usage: TokenUsage | None, *, turn: int = 0) -> None:
    """Log one assistant settlement.

    :param session: session to append to.
    :param text: visible text of the assembled message.
    :param usage: provider usage, or ``None`` for a settlement that reported none.
    :param turn: turn index.
    """
    message = create_assistant_message([TextBlock(text=text)], "deepseek", "deepseek-chat")
    session.append(
        "assistant/message",
        AssistantMessageData(turn=turn, step=0, message=message, usage=usage),
    )


def close_turn(session: Session, turn: int = 0) -> None:
    """Close the open step and turn.

    :param session: session to append to.
    :param turn: turn index.
    """
    session.append("step/end", StepEndData(turn=turn, step=0))
    session.append("turn/end", TurnEndData(turn=turn, reason=CompletedTurnEnd()))


# ---------------------------------------------------------------------------
# estimate (§6.1)
# ---------------------------------------------------------------------------


def test_estimate_message_prices_an_empty_system_prompt_as_zero() -> None:
    assert estimate_system_message(create_system_message("")) == 0
    assert estimate_message(create_system_message("")) == 0
    # A blank-only prompt is "no prompt" too: every block trims to nothing.
    assert estimate_system_message(create_system_message("   \n\t\n")) == 0


def test_estimate_system_message_separates_blocks_with_two_characters() -> None:
    message = create_system_message("alpha\n\nbeta")
    # "alpha" (5) + separator (2) + "beta" (4) = 11 characters.
    assert estimate_system_message(message) == (11 + 3) // 4 + 4 == 7


def test_estimate_message_counts_cjk_characters_not_utf8_bytes() -> None:
    # 8 CJK characters are 24 UTF-8 bytes but 8 characters: ceil(8/4) + 4.
    assert estimate_content([TextBlock(text="压缩上下文测试用")]) == 2 + 4
    assert estimate_message(create_user_message([TextBlock(text="压缩上下文测试用")])) == 2 + 4 + 4


def test_estimate_counts_an_astral_character_as_two_utf16_units() -> None:
    # JavaScript String.length counts a surrogate pair as 2, so the port does too.
    assert estimate_content([TextBlock(text="😀")]) == 1 + 4
    assert estimate_content([TextBlock(text="😀😀😀😀")]) == 2 + 4


def test_estimate_content_prices_reasoning_and_tool_calls() -> None:
    assert estimate_content([ReasoningBlock(text="think")]) == 2 + 4
    block = ToolCallBlock(id="call-1", name="bash", arguments='{"command":"echo mock"}')
    assert estimate_content([block]) == 1 + 6 + 4


def test_estimate_structural_block_uses_compact_json_without_offloaded() -> None:
    attachment = ImageAttachmentRef(attachmentId="a-1", mediaType="image/png", bytes=10, width=2, height=2)
    reference = ImageBlock(attachment=attachment)
    offloaded = ImageBlock(attachment=attachment, offloaded=True)
    # 31 tokens for the compact reference JSON (4 + ceil(107 / 4)).
    assert estimate_structural_block(reference) == 31
    # The offload mark is not part of the reference price.
    assert estimate_structural_block(offloaded) == 31


def test_estimate_tools_tokens_prices_the_whole_schema_list() -> None:
    assert estimate_tools_tokens(None) == 0
    empty = EpochHeader(config={}, tools=[])
    assert estimate_tools_tokens(empty) == 0
    header = EpochHeader(
        config={"provider": "deepseek", "model": "deepseek-chat"},
        tools=[{"name": "bash", "description": "run", "parameters": {"type": "object", "properties": {}}}],
    )
    rendered = json.dumps(
        header.tools[0].model_dump(mode="json", by_alias=True, exclude_none=True), separators=(",", ":")
    )
    assert estimate_tools_tokens(header) == (len(f"[{rendered}]") + 3) // 4 + 4


# ---------------------------------------------------------------------------
# measure (§6.2)
# ---------------------------------------------------------------------------


def test_measure_reuses_provider_usage_when_the_anchor_matches() -> None:
    session = new_session()
    open_turn(session)
    session.append("user/message", create_user_message([TextBlock(text="hello world")]))
    session.append("system/message", SystemMessageData(turn=0, step=0, message=create_system_message("You are helpful.")))
    settle(session, "hi there", TokenUsage(inputTokens=100, outputTokens=20, cacheReadTokens=30, totalTokens=150))
    close_turn(session)

    measurement = TokenMeter().measure(session)

    assert measurement.baseline_kind == "usage"
    assert measurement.baseline_tokens == 150
    assert measurement.baseline_usage is not None
    assert measurement.baseline_usage.inputTokens == 100
    assert measurement.surface_delta_tokens == 0
    assert measurement.total_tokens == 150
    assert measurement.log_revision == session.last_seq + 1
    # The user message, the system prompt, and the assistant settlement.
    assert [node.seq for node in measurement.nodes] == session.surface_nodes()
    assert [node.tokens for node in measurement.nodes] == [11, 8, 10]
    assert all(node.tokens == node.heuristic_tokens for node in measurement.nodes)
    assert measurement.surface_tokens == sum(node.tokens for node in measurement.nodes)


def test_measure_falls_back_to_estimated_when_the_router_changed() -> None:
    session = new_session()
    open_turn(session)
    session.append("user/message", create_user_message([TextBlock(text="hello")]))
    settle(session, "done", TokenUsage(inputTokens=500, outputTokens=5, totalTokens=505))
    close_turn(session)
    # A new turn re-logs the envelope for another model: the old usage no longer applies.
    session.append("turn/start", TurnStartData(turn=1))
    session.append(
        "request/header",
        RequestHeaderData(header=EpochHeader(config={"provider": "deepseek", "model": "deepseek-reasoner"})),
    )

    measurement = TokenMeter().measure(session)

    assert measurement.baseline_kind == "estimated"
    assert measurement.baseline_usage is None
    assert measurement.surface_delta_tokens == 0
    assert measurement.total_tokens == measurement.baseline_tokens == measurement.surface_tokens


def test_measure_falls_back_to_estimated_when_usage_is_below_the_anchor() -> None:
    session = new_session()
    open_turn(session)
    session.append("user/message", create_user_message([TextBlock(text="x" * 400)]))
    settle(session, "y" * 400, TokenUsage(inputTokens=10, outputTokens=1, totalTokens=11))
    close_turn(session)

    measurement = TokenMeter().measure(session)

    assert measurement.baseline_kind == "estimated"
    assert measurement.total_tokens == measurement.baseline_tokens >= 200


def test_measure_without_a_header_or_surface_reports_none() -> None:
    measurement = TokenMeter().measure(new_session())

    assert measurement.baseline_kind == "none"
    assert measurement.baseline_tokens == 0
    assert measurement.total_tokens == 0
    assert measurement.surface_tokens == 0
    assert measurement.nodes == ()
    assert measurement.baseline_usage is None


def test_measure_prices_the_effective_request_header_it_is_given() -> None:
    session = new_session()
    session.append("user/message", create_user_message([TextBlock(text="hello")]))
    logged = TokenMeter().measure(session)
    # No envelope and a non-empty surface: the complete heuristic price, no delta.
    assert logged.baseline_kind == "estimated"
    assert logged.baseline_usage is None
    assert logged.surface_tokens == 2 + 4 + 4

    # The proposed envelope replaces the logged one for pricing, and its tools
    # price in too, so the baseline grows by exactly the schema price.
    proposed_header = EpochHeader(
        config={"provider": "deepseek", "model": "deepseek-chat"},
        tools=[{"name": "bash", "description": "run", "parameters": {"type": "object", "properties": {}}}],
    )
    proposed = TokenMeter().measure(session, proposed_header)
    assert proposed.baseline_kind == "estimated"
    assert proposed.surface_tokens == logged.surface_tokens
    assert proposed.baseline_tokens == logged.baseline_tokens + estimate_tools_tokens(proposed_header)
    assert proposed.baseline_tokens > logged.total_tokens


def test_measure_tracks_a_replacing_surface() -> None:
    session = new_session()
    open_turn(session)
    session.append("user/message", create_user_message([TextBlock(text="first message here")]))
    session.append("user/message", create_user_message([TextBlock(text="second message here")]))
    close_turn(session)
    before = TokenMeter().measure(session)
    first, second = before.nodes[0].seq, before.nodes[1].seq
    summary = create_user_message([TextBlock(text="summary")])
    # A compaction replaces the two user messages with one summary message.
    session.append(
        "user/message",
        summary,
        surface_op={"op": "replace", "startSeq": first, "endSeq": second},
        source_event_seqs=[first, second],
    )

    after = TokenMeter().measure(session)

    assert len(after.nodes) == 1
    assert after.surface_tokens == estimate_message(summary)
    assert after.surface_tokens < before.surface_tokens
    assert [node.seq for node in after.nodes] == session.surface_nodes()


def test_measure_rejects_a_replacement_of_an_absent_range() -> None:
    from dsh.contracts.events import ReplaceSurfaceOp  # noqa: PLC0415 - corruption fixture only
    from dsh.llm.token_meter.meter import _Node, _plan_surface_tokens  # noqa: PLC0415 - internal invariant

    session = new_session()
    session.append("user/message", create_user_message([TextBlock(text="hello")]))
    # A committed log is surface-validated at append time, so a range the surface
    # no longer holds can only arrive through corrupt storage.
    corrupt = session.events[0].model_copy(
        update={"surfaceOp": ReplaceSurfaceOp(op="replace", startSeq=99, endSeq=99)}
    )
    surface = [_Node(seq=session.events[0].seq, heuristic_tokens=10)]

    with pytest.raises(ValueError, match="invalid current range"):
        _plan_surface_tokens(surface, corrupt)


def test_price_surface_keeps_the_fixed_heuristic_without_route_pricing() -> None:
    from dsh.llm.token_meter.meter import _Node  # noqa: PLC0415 - internal shape under test

    priced, total = price_surface([_Node(seq=3, heuristic_tokens=7)])
    assert total == 7
    assert priced == [TokenSurfaceNode(seq=3, tokens=7, heuristic_tokens=7)]


def test_price_surface_rejects_attachment_pricing_it_cannot_project() -> None:
    from dsh.llm.token_meter.meter import _Node  # noqa: PLC0415 - internal shape under test

    with pytest.raises(NotImplementedError):
        price_surface([_Node(seq=0, heuristic_tokens=1)], pricing=object())


def test_usage_tokens_sums_disjoint_buckets() -> None:
    usage = TokenUsage(inputTokens=10, outputTokens=5, cacheReadTokens=3, cacheWriteTokens=2, reasoningTokens=4)
    assert usage_tokens(usage) == 20


# ---------------------------------------------------------------------------
# context pressure
# ---------------------------------------------------------------------------


def test_context_pressure_reads_the_newest_usage_and_capacity() -> None:
    from dsh.contracts.events import RequestContext  # noqa: PLC0415 - one event contract under test

    session = new_session()
    open_turn(session)
    session.append("request/context", RequestContext(provider="deepseek", model="deepseek-chat", contextWindow=65_536))
    settle(session, "first", TokenUsage(inputTokens=100, outputTokens=20, cacheReadTokens=30, totalTokens=150))
    settle(session, "second", TokenUsage(inputTokens=200, outputTokens=40, cacheReadTokens=50, totalTokens=290))
    close_turn(session)

    pressure = TokenMeter().context_pressure(session)

    # Prompt-side only, from the newest sample: 200 input + 50 cache read.
    assert pressure.pressure_tokens == 250
    assert pressure.context_window == 65_536


def test_context_pressure_reports_absent_fields_as_none() -> None:
    session = new_session()
    session.append("user/message", create_user_message([TextBlock(text="hello")]))

    pressure = TokenMeter().context_pressure(session)

    assert pressure.pressure_tokens is None
    assert pressure.context_window is None


def test_context_pressure_takes_the_newest_capacity_source() -> None:
    from dsh.contracts.events import RequestContext  # noqa: PLC0415 - one event contract under test

    session = new_session()
    session.append("request/context", RequestContext(provider="deepseek", model="deepseek-chat", contextWindow=65_536))
    # A later envelope that carries its own capacity wins: the meter reads sources
    # in log order rather than preferring one event type.
    session.append(
        "request/header",
        RequestHeaderData(
            header=EpochHeader(
                config={"provider": "deepseek", "model": "deepseek-chat"},
                context={"contextWindow": 131_072},
            )
        ),
    )

    assert TokenMeter().context_pressure(session).context_window == 131_072


# ---------------------------------------------------------------------------
# usage and pricing (§6.9)
# ---------------------------------------------------------------------------


def test_session_usage_groups_by_turn_without_double_counting_cache() -> None:
    session = new_session()
    open_turn(session, turn=0)
    settle(
        session,
        "a",
        TokenUsage(inputTokens=100, outputTokens=20, cacheReadTokens=30, cacheWriteTokens=5, totalTokens=155),
        turn=0,
    )
    settle(session, "b", TokenUsage(inputTokens=50, outputTokens=10, totalTokens=60), turn=0)
    close_turn(session, turn=0)
    open_turn(session, turn=1)
    settle(session, "c", TokenUsage(inputTokens=70, outputTokens=7, cacheReadTokens=3, totalTokens=80), turn=1)
    close_turn(session, turn=1)

    turns = turn_usage(session)
    usage = session_usage(session)

    assert [turn.turn for turn in turns] == [0, 1]
    assert [turn.requests for turn in turns] == [2, 1]
    assert turns[0].input_tokens == 150
    assert turns[0].cache_read_tokens == 30
    assert turns[0].cache_write_tokens == 5
    assert turns[0].output_tokens == 30
    assert turns[0].total_tokens == 150 + 30 + 5 + 30
    assert usage.input_tokens == 220
    assert usage.cache_read_tokens == 33
    assert usage.cache_write_tokens == 5
    assert usage.output_tokens == 37
    assert usage.total_tokens == 220 + 33 + 5 + 37
    # deepseek-chat bills 0.27 input / 0.07 cache read / 1.10 output per Mtok.
    expected = (220 * 0.27 + 33 * 0.07 + 5 * 0.0 + 37 * 1.10) / 1_000_000
    assert usage.cost_usd == pytest.approx(expected)
    assert usage.turns[0].cost_usd is not None


def test_session_usage_ignores_attempts_and_unreported_settlements() -> None:
    session = new_session()
    open_turn(session)
    session.append("assistant/attempt", AssistantAttemptData(turn=0, step=0, stream=[], usage={"inputTokens": 999}))
    settle(session, "no usage", None)
    settle(session, "one request", TokenUsage(inputTokens=10, outputTokens=1, totalTokens=11))
    close_turn(session)

    usage = session_usage(session)

    assert len(usage.turns) == 1
    assert usage.turns[0].requests == 1
    assert usage.total_tokens == 11


def test_session_usage_reports_compaction_savings() -> None:
    session = new_session()
    open_turn(session)
    settle(session, "x", TokenUsage(inputTokens=10, outputTokens=1, totalTokens=11))
    close_turn(session)
    session.append(
        "compaction/summary",
        {
            "compactionId": "c-1",
            "summary": [{"type": "text", "text": "summary text"}],
            "shadowedRange": {"start": 1, "end": 2},
            "shadowedSeqs": [1, 2],
            "shadowedTokenCount": 400,
            "provider": "deepseek",
            "model": "deepseek-chat",
        },
    )
    session.append(
        "compaction/prune",
        {"shadowedRange": {"start": 5, "end": 5}, "shadowedSeqs": [5], "shadowedTokenCount": 100},
    )

    usage = session_usage(session)

    assert usage.compaction_count == 1
    assert usage.compaction_shadowed_tokens == 500
    assert usage.compaction_summary_tokens == 3 + 4  # 12 characters at 4 chars per token, plus framing
    assert usage.compaction_saved_tokens == 500 - (3 + 4)


def test_session_usage_leaves_cost_unknown_for_an_unpriced_route() -> None:
    session = new_session()
    session.append("turn/start", TurnStartData(turn=0))
    session.append("step/start", StepStartData(turn=0, step=0))
    message = create_assistant_message([TextBlock(text="mock")], "mock", "mock-echo")
    session.append(
        "assistant/message",
        AssistantMessageData(turn=0, step=0, message=message, usage=TokenUsage(inputTokens=5, outputTokens=2)),
    )
    close_turn(session)

    usage = session_usage(session)

    assert usage.total_tokens == 7
    assert usage.turns[0].cost_usd is None
    assert usage.cost_usd is None


def test_pricing_projects_cost_and_refuses_unknown_routes() -> None:
    price = price_for("deepseek", "deepseek-chat")
    assert price is not None
    assert cost_of(price, input_tokens=1_000_000, output_tokens=1_000_000) == pytest.approx(0.27 + 1.10)
    assert cost_of(price, cache_read_tokens=1_000_000) == pytest.approx(0.07)
    assert cost_of(None, input_tokens=1_000_000) is None
    assert price_for("deepseek", "gpt-4o") is None
    assert price_for("mock", "mock-echo") is None
    assert price_for("deepseek-reasoner", "deepseek-reasoner") is None


def test_pricing_maps_both_public_deepseek_models() -> None:
    assert set(price_for("deepseek", name).output_per_mtok for name in ("deepseek-chat", "deepseek-reasoner")) == {  # type: ignore[union-attr]
        1.10,
        2.19,
    }
    chat = price_for("deepseek", "deepseek-chat")
    reasoner = price_for("deepseek", "deepseek-reasoner")
    assert isinstance(chat, ModelPrice) and isinstance(reasoner, ModelPrice)
    # The thinking model costs more on every bucket it bills.
    assert reasoner.input_per_mtok > chat.input_per_mtok
    assert reasoner.cache_read_per_mtok > chat.cache_read_per_mtok
