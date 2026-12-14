"""Parity verification against installed DeepSeek Harness 0.2.2-rc.5:

1. Event-level SQLite FTS5 session-query & shadowed tool/result recovery after restart;
2. Cross-session / cross-project scope, SESSION_QUERY_TOOL_UNAUTHORIZED, and open-step upper bound;
3. Unmodified Python v4 session logs passing official DSH ``dsh-session-format-v3-to-v4`` validator;
4. ``.jsonl.zstd`` cold-read, safe multi-frame append without plaintext shadowing, and 2-level layout discovery.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import zstandard
from fastapi.testclient import TestClient

from dsh.compaction.engine import BasicCompactionEngine
from dsh.compaction.tool_result_pruner import ToolResultPruner
from dsh.contracts.events import (
    AssistantMessageData,
    CompletedTurnEnd,
    RequestContext,
    RequestHeaderData,
    StepEndData,
    StepStartData,
    SystemMessageData,
    ToolCallData,
    ToolResultData,
    TurnEndData,
    TurnStartData,
    dumps_event,
)
from dsh.contracts.llm import (
    BlockEndChunk,
    BlockStartChunk,
    FinishChunk,
    LlmCallConfig,
    LlmModelContext,
    LlmModelInfo,
    StopFinishReason,
    TextDeltaChunk,
    TokenUsage,
)
from dsh.contracts.messages import (
    ReasoningBlock,
    TextBlock,
    ToolCallBlock,
    create_assistant_message,
    create_system_message,
    create_tool_result_message,
    create_user_message,
)
from dsh.contracts.tools import ToolDefinition, ToolRunContext
from dsh.core.agent import Agent, LoopConfig
from dsh.core.system_prompt import SystemPromptAssembler
from dsh.llm.token_meter import TokenMeter
from dsh.server.app import create_app
from dsh.server.state import build_state
from dsh.session.persistence_jsonl import JsonlSessionStore, to_ts_header_line
from dsh.session_query import SessionSearchIndex, SqliteSessionQueryEngine

_OFFICIAL_V4_VALIDATOR = (
    Path(__file__).resolve().parents[2] / "frontend" / "node_modules" / "@deepseek-ai"
    / "dsh-session-format-v3-to-v4" / "lib" / "index.js"
)


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class _FixedReadTool(ToolDefinition):
    name = "fixture_read"
    description = "Return a fixture text file."
    parameters: dict[str, Any] = {"type": "object", "properties": {}}

    def __init__(self, body: str) -> None:
        self._body = body

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> str:
        _ = (args, exec_ctx)
        return self._body


class _ScriptedLlm:
    small_window = 9_000

    def __init__(self, scripts: list[list[Any]]) -> None:
        self._scripts = list(scripts)
        self._index = 0

    def resolve_model(self, provider: str, model: str) -> LlmModelInfo:
        window = 128_000 if model != "tiny-model" else self.small_window
        return LlmModelInfo(
            id=model,
            name=model,
            provider=provider,
            context=LlmModelContext(contextWindow=window),
            defaultMaxTokens=512,
        )

    async def stream(self, request: Any) -> AsyncIterator[Any]:
        _ = request
        idx = min(self._index, len(self._scripts) - 1)
        self._index += 1
        for chunk in self._scripts[idx]:
            yield chunk


def _text_chunks(text: str, *, reasoning: str | None = None) -> list[Any]:
    chunks: list[Any] = []
    idx = 0
    if reasoning:
        chunks.extend([
            BlockStartChunk(index=idx, blockType="reasoning"),
            BlockEndChunk(index=idx, block=ReasoningBlock(text=reasoning)),
        ])
        idx += 1
    chunks.extend([
        BlockStartChunk(index=idx, blockType="text"),
        TextDeltaChunk(index=idx, text=text),
        BlockEndChunk(index=idx, block=TextBlock(text=text)),
        FinishChunk(
            reason=StopFinishReason(),
            usage=TokenUsage(inputTokens=120, outputTokens=20, totalTokens=140),
        ),
    ])
    return chunks


def _tool_call_chunks(call_id: str, name: str, arguments: str = "{}") -> list[Any]:
    return [
        BlockStartChunk(index=0, blockType="tool-call"),
        BlockEndChunk(index=0, block=ToolCallBlock(id=call_id, name=name, arguments=arguments)),
        FinishChunk(
            reason=StopFinishReason(),
            usage=TokenUsage(inputTokens=100, outputTokens=15, totalTokens=115),
        ),
    ]


def _extract_json_fence(markdown_text: str) -> dict[str, Any]:
    match = re.search(r"```json\s*(\{.*\})\s*```", markdown_text, flags=re.DOTALL)
    assert match is not None, f"missing json fence in:\n{markdown_text}"
    return json.loads(match.group(1))


# ---------------------------------------------------------------------------
# 1 & 2. Compacted tool/result recovery, noise exclusion, cross-project scope & step bound
# ---------------------------------------------------------------------------


async def test_compacted_tool_result_recovery_scope_and_step_bound(tmp_path: Path) -> None:
    home = tmp_path / "dsh-home"
    proj_a = tmp_path / "project-A"
    proj_b = tmp_path / "project-B"
    proj_a.mkdir()
    proj_b.mkdir()

    lines_36 = [f"line {i:02d}: filler content" for i in range(1, 36)] + ["line 36: TOOLONLYV7Q9"]
    body_36 = "\n".join(lines_36)

    # --- Process 1: create A1 (with tool/result + manual compaction), A2 (proj A), B1 (proj B) ---
    state1 = build_state(home=home)
    state1.registry.register(_FixedReadTool(body_36))

    s_a1 = state1.create_session(cwd=str(proj_a), title="Session A1")
    s_a2 = state1.create_session(cwd=str(proj_a), title="Session A2")
    s_b1 = state1.create_session(cwd=str(proj_b), title="Session B1")

    llm = _ScriptedLlm([
        _tool_call_chunks("call-1", "fixture_read"),
        _text_chunks("File inspected.", reasoning="SECRETREASONINGX99"),
        _text_chunks("Checkpoint complete."),
    ])
    prompt = SystemPromptAssembler(cwd=str(proj_a))
    agent_a1 = Agent(
        session=s_a1,
        llm=llm,
        tools=state1.registry,
        pipeline=state1.pipeline,
        prompt=prompt,
        config=LoopConfig(model=LlmCallConfig(provider="deepseek", model="deepseek-flash")),
    )
    agent_a1.enqueue(create_user_message([TextBlock(text="VISIBLEK3Q8 inspect input.txt")]))
    await agent_a1.run()

    # Locate original tool/result event and record canonical SHA-256 before compaction
    tr_events = [ev for ev in s_a1.events if ev.type == "tool/result"]
    assert len(tr_events) == 1
    tr_ev = tr_events[0]
    tr_seq = tr_ev.seq
    tr_raw_before = dumps_event(tr_ev)
    tr_sha_before = _canonical_sha256(tr_raw_before)

    # Seed A2 and B1 with VISIBLEK3Q8
    for sess, label in ((s_a2, "A2"), (s_b1, "B1")):
        sess.append("turn/start", TurnStartData(turn=1))
        sess.append("step/start", StepStartData(turn=1, step=1))
        sess.append(
            "system/message",
            SystemMessageData(turn=1, step=1, message=create_system_message("SYSTEMNOISEZ88")),
            surface_op="append",
        )
        sess.append(
            "user/message",
            create_user_message([TextBlock(text=f"VISIBLEK3Q8 from {label}")]),
            surface_op="append",
        )
        sess.append(
            "assistant/message",
            AssistantMessageData(
                turn=1,
                step=1,
                message=create_assistant_message(
                    [ReasoningBlock(text="SECRETREASONINGX99"), TextBlock(text=f"Reply {label}")],
                    "deepseek",
                    "deepseek-flash",
                ),
            ),
            surface_op="append",
        )
        sess.append("step/end", StepEndData(turn=1, step=1))
        sess.append("turn/end", TurnEndData(turn=1, reason=CompletedTurnEnd()))

    # Idle manual compaction on A1: summary "Checkpoint complete." omits TOOLONLYV7Q9
    meter = TokenMeter()
    engine_compact = BasicCompactionEngine(meter=meter, runtime=llm)
    compact_res = await engine_compact.compact_now(agent_a1)
    assert compact_res is not None
    assert tr_seq in compact_res.shadowed_seqs

    # Verify effective surface no longer contains TOOLONLYV7Q9
    surface_text = "\n".join(json.dumps(m.model_dump(mode="json")) for m in s_a1.derive_messages())
    assert "TOOLONLYV7Q9" not in surface_text

    a1_id, a2_id, b1_id = s_a1.id, s_a2.id, s_b1.id
    state1.store.close()
    state1.search_index.close()

    # --- Process 2: fresh AppState cold restart ---
    state2 = build_state(home=home)
    try:
        # 1a. Model tool session_event_search locates shadowed tool/result seq without knowing seq beforehand
        ev_search = await state2.pipeline.execute(
            call_id="call-ev-search",
            name="session_event_search",
            arguments=json.dumps({"query": "TOOLONLYV7Q9"}),
            session_id=a1_id,
            cwd=str(proj_a),
        )
        assert not ev_search.isError
        ev_text = ev_search.content[0].text
        assert f"seq {tr_seq} | tool/result | shadowed" in ev_text
        assert "TOOLONLYV7Q9" in ev_text

        # 1b. Model tool session_event_read returns full original event deeply equal to pre-compaction event
        ev_read = await state2.pipeline.execute(
            call_id="call-ev-read",
            name="session_event_read",
            arguments=json.dumps({"seq": tr_seq}),
            session_id=a1_id,
            cwd=str(proj_a),
        )
        assert not ev_read.isError
        parsed_event = _extract_json_fence(ev_read.content[0].text)
        assert parsed_event == tr_raw_before
        assert _canonical_sha256(parsed_event) == tr_sha_before

        # 1c. Noise exclusion: system/message & reasoning blocks must NOT match
        for noise in ("SYSTEMNOISEZ88", "SECRETREASONINGX99"):
            noise_page = state2.session_query.search_sessions(query=noise)
            assert noise_page.items == [], f"unexpected search hit for excluded content {noise}"

        # 1d. HTTP /api/sessions/search returns bestMatch with exact seq & surface
        app = create_app(state2)
        with TestClient(app) as client:
            res = client.get("/api/sessions/search", params={"q": "TOOLONLYV7Q9", "reindex": "true"})
            assert res.status_code == 200
            hits = res.json()["hits"]
            assert len(hits) == 1
            assert hits[0]["sessionId"] == a1_id
            assert hits[0]["bestMatch"]["seq"] == tr_seq
            assert hits[0]["bestMatch"]["type"] == "tool/result"
            assert hits[0]["bestMatch"]["surface"] == "shadowed"

            # 2a. Low-level search_sessions: no cwd -> 3; proj_a -> 2
            all_3 = state2.session_query.search_sessions(query="VISIBLEK3Q8")
            assert {item.header.id for item in all_3.items} == {a1_id, a2_id, b1_id}
            proj_a_2 = state2.session_query.search_sessions(
                query="VISIBLEK3Q8",
                session_filters=[{"kind": "cwd", "values": [str(proj_a)]}],
            )
            assert {item.header.id for item in proj_a_2.items} == {a1_id, a2_id}

            # 2b. Model tool session_search as A1 -> ONLY A2 (same cwd, excludes self)
            model_search = await state2.pipeline.execute(
                call_id="call-sess-search",
                name="session_search",
                arguments=json.dumps({"query": "VISIBLEK3Q8"}),
                session_id=a1_id,
                cwd=str(proj_a),
            )
            assert not model_search.isError
            out = model_search.content[0].text
            assert "Session search results (1):" in out
            assert a2_id in out
            assert a1_id not in out
            assert b1_id not in out

            # 2c. Model tool session_event_search as A1 targeting B1 -> SESSION_QUERY_TOOL_UNAUTHORIZED
            cross_err = await state2.pipeline.execute(
                call_id="call-cross-unauth",
                name="session_event_search",
                arguments=json.dumps({"session_id": b1_id, "query": "VISIBLEK3Q8"}),
                session_id=a1_id,
                cwd=str(proj_a),
            )
            assert cross_err.isError
            assert cross_err.error.info is not None
            assert cross_err.error.info.code == "SESSION_QUERY_TOOL_UNAUTHORIZED"

            # 2d. Self-session search during an open step excludes the current step's events
            live_a1 = state2.session(a1_id)
            live_a1.append("turn/start", TurnStartData(turn=2))
            live_a1.append("step/start", StepStartData(turn=2, step=1))
            live_a1.append(
                "user/message",
                create_user_message([TextBlock(text="CURRENTSTEPONLY999")]),
                surface_op="append",
            )
            self_step_res = await state2.pipeline.execute(
                call_id="call-self-step",
                name="session_event_search",
                arguments=json.dumps({"query": "CURRENTSTEPONLY999"}),
                session_id=a1_id,
                cwd=str(proj_a),
            )
            assert not self_step_res.isError
            assert "No prior event matches found." in self_step_res.content[0].text

            # 2e. Deleting A2 removes it from subsequent search results immediately (no stale ghosts)
            state2.delete_session(a2_id)
            after_del = state2.session_query.search_sessions(query="VISIBLEK3Q8")
            assert a2_id not in {item.header.id for item in after_del.items}
    finally:
        state2.store.close()
        state2.search_index.close()


# ---------------------------------------------------------------------------
# 3. Official DSH v4 validator acceptance (ZERO log modifications)
# ---------------------------------------------------------------------------


async def test_python_v4_log_passes_official_dsh_validator_unmodified(tmp_path: Path) -> None:
    home = tmp_path / "v4-home"
    work = tmp_path / "workspace"
    work.mkdir()

    # Large tool output (> 8192 chars) to also exercise idle model-switch safety (no out-of-turn tool/result prune)
    large_body = ("A" * 5000) + "\nMIDDLE_TOKEN\n" + ("B" * 5000)

    state = build_state(home=home)
    state.registry.register(_FixedReadTool(large_body))
    session = state.create_session(cwd=str(work), title="V4 Compliance")

    llm = _ScriptedLlm([
        _tool_call_chunks("call-big", "fixture_read"),
        _text_chunks("Finished reading."),
        _text_chunks("Compact summary one."),
        _text_chunks("Compact summary after switch."),
    ])
    agent = Agent(
        session=session,
        llm=llm,
        tools=state.registry,
        pipeline=state.pipeline,
        prompt=SystemPromptAssembler(cwd=str(work)),
        config=LoopConfig(model=LlmCallConfig(provider="deepseek", model="deepseek-flash")),
    )
    agent.enqueue(create_user_message([TextBlock(text="Read the big file")]))
    await agent.run()

    # Inbox insertion and claim are durable rc.5 events on either side of turn/start.
    assert [event.type for event in session.events[:6]] == [
        "agent/inbox/spliced", "turn/start", "agent/inbox/spliced",
        "step/start", "system/message", "user/message",
    ]
    assert session.events[4].data.turn == 1
    assert session.events[4].data.step == 1

    # Idle manual compaction -> must emit explicit "turn": null on compaction/start and compaction/end
    meter = TokenMeter()
    pruner = ToolResultPruner(meter=meter)
    compactor = BasicCompactionEngine(
        meter=meter,
        runtime=llm,
        pruner=pruner,
        config={"headroomTokens": 500, "retainTokens": 0},
    )
    # Idle model-switch compaction (owner=None) against smaller window -> must NOT emit out-of-turn tool/result prune
    # The full built-in tool catalog is fixed overhead, outside compactable history.
    # Keep the 80% pressure threshold 1200 tokens below the uncompressed request,
    # midway through the ~2500-token fixture, even as tool schemas change.
    before = meter.measure(session).total_tokens
    llm.small_window = (before - 1200) * 5 // 4
    switched = await compactor.compact_for_model_switch(
        agent,
        {"provider": "deepseek", "model": "tiny-model"},
        owner=None,
    )
    assert switched is not None
    assert meter.measure(session).total_tokens < before - 1200
    assert not any(ev.type == "compaction/prune" for ev in session.events), (
        "idle maintenance compaction must not write out-of-turn tool/result replacements"
    )
    # Second turn followed by idle manual compaction -> emits explicit "turn": null on compaction/start and compaction/end
    agent.enqueue(create_user_message([TextBlock(text="Second turn for manual compact")]))
    await agent.run()
    res_manual = await compactor.compact_now(agent)
    assert res_manual is not None
    state.store.close()
    state.search_index.close()

    log_path = home / "sessions" / session.id / "session.v4.jsonl"
    raw_lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert raw_lines[0]["type"] == "session"
    assert raw_lines[0]["version"] == 4

    compaction_markers = [row for row in raw_lines[1:] if row["type"] in ("compaction/start", "compaction/end")]
    assert len(compaction_markers) >= 2
    for row in compaction_markers:
        assert "turn" in row["data"], f"{row['type']} omitted required 'turn' key"
        assert row["data"]["turn"] is None

    # Run the official project-pinned DSH v4 validator over the UNMODIFIED Python log!
    if not _OFFICIAL_V4_VALIDATOR.is_file():
        pytest.skip("install frontend dependencies to run the official v4 validator")

    node_script = """
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
const [validatorPath, logPath] = process.argv.slice(1);
const mod = await import(pathToFileURL(validatorPath).href);
const lines = readFileSync(logPath, 'utf8').trim().split(/\\r?\\n/).map(l => JSON.parse(l));
const header = lines[0];
const events = lines.slice(1);
const { KNOWN_SESSION_EVENT_TYPES } = await import(new URL('../../dsh-session/lib/index.js', pathToFileURL(validatorPath)));
for (const ev of events) {
  mod.assertV4RowAdmission(ev);
}
mod.assertReleasedV4Relationships({ header, events }, KNOWN_SESSION_EVENT_TYPES);
console.log('OFFICIAL_V4_VALIDATOR_OK', events.length);
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_script, "--", str(_OFFICIAL_V4_VALIDATOR), str(log_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Official DSH v4 validator rejected Python log:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "OFFICIAL_V4_VALIDATOR_OK" in proc.stdout


# ---------------------------------------------------------------------------
# 4. .jsonl.zstd cold-read, two-level directory reindex, and safe multi-frame append
# ---------------------------------------------------------------------------


def test_zstd_two_level_reindex_and_safe_append_without_shadowing(tmp_path: Path) -> None:
    sessions_root = tmp_path / "sessions"
    proj_dir = tmp_path / "proj-zstd"
    proj_dir.mkdir()

    def _write_zstd_session(target_dir: Path, sid: str, user_text: str, tool_text: str) -> Path:
        target_dir.mkdir(parents=True, exist_ok=True)
        header = to_ts_header_line(
            JsonlSessionStore(tmp_path / "_tmp").create(cwd=str(proj_dir)).header
        )
        header["id"] = sid
        header["createdAt"] = 1_796_780_000_000
        events = [
            {"seq": 0, "time": 1_796_780_000_001, "type": "turn/start", "data": {"turn": 1}},
            {"seq": 1, "time": 1_796_780_000_002, "type": "step/start", "data": {"turn": 1, "step": 1}},
            {
                "seq": 2,
                "time": 1_796_780_000_003,
                "type": "user/message",
                "surfaceOp": "append",
                "data": {
                    "id": "u-1",
                    "role": "user",
                    "content": [{"type": "text", "text": user_text}],
                    "source": {"kind": "user"},
                },
            },
            {
                "seq": 3,
                "time": 1_796_780_000_004,
                "type": "tool/call",
                "data": {"turn": 1, "step": 1, "callId": "c-1", "name": "read", "arguments": "{}"},
            },
            {
                "seq": 4,
                "time": 1_796_780_000_005,
                "type": "tool/result",
                "surfaceOp": "append",
                "sourceEventSeqs": [3],
                "data": {
                    "turn": 1,
                    "step": 1,
                    "message": {
                        "id": "tr-1",
                        "role": "tool",
                        "toolCallId": "c-1",
                        "content": [{"type": "text", "text": tool_text}],
                        "isError": False,
                        "source": {"kind": "tool", "callId": "c-1"},
                    },
                },
            },
            {"seq": 5, "time": 1_796_780_000_006, "type": "step/end", "data": {"turn": 1, "step": 1}},
            {
                "seq": 6,
                "time": 1_796_780_000_007,
                "type": "turn/end",
                "data": {"turn": 1, "reason": {"kind": "completed"}},
            },
        ]
        raw_jsonl = "\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in [header, *events]) + "\n"
        zstd_path = target_dir / "session.v4.jsonl.zstd"
        zstd_path.write_bytes(zstandard.ZstdCompressor().compress(raw_jsonl.encode("utf-8")))
        return zstd_path

    sid_flat = "zstd-flat-1"
    sid_nested = "zstd-nested-2"
    _write_zstd_session(sessions_root / sid_flat, sid_flat, "VISIBLEK3Q8 flat", "TOOLONLYV7Q9 flat result")
    _write_zstd_session(
        sessions_root / "--proj-zstd--" / sid_nested,
        sid_nested,
        "VISIBLEK3Q8 nested",
        "TOOLONLYV7Q9 nested result",
    )

    # 1. Fresh SessionSearchIndex.reindex_all() finds BOTH .jsonl.zstd logs (1-level & 2-level)
    index = SessionSearchIndex(tmp_path / "idx-home")
    try:
        indexed_count = index.reindex_all(sessions_root)
        assert indexed_count == 2
        hits_visible = index.search("VISIBLEK3Q8")
        assert {h.sessionId for h in hits_visible} == {sid_flat, sid_nested}
        hits_tool = index.search("TOOLONLYV7Q9")
        assert {h.sessionId for h in hits_tool} == {sid_flat, sid_nested}
        assert all(h.bestMatch is not None and h.bestMatch.seq == 4 and h.bestMatch.type == "tool/result" for h in hits_tool)
    finally:
        index.close()

    # 2. Opening a .jsonl.zstd session and appending a new event must NOT create a shadowing .jsonl file
    store1 = JsonlSessionStore(sessions_root)
    sess = store1.open(sid_flat)
    assert sess is not None
    assert len(sess.events) == 7
    sess.append("turn/start", TurnStartData(turn=2))
    store1.close()

    assert not (sessions_root / sid_flat / "session.v4.jsonl").exists(), "must not create shadowing plaintext .jsonl"
    assert (sessions_root / sid_flat / "session.v4.jsonl.zstd").is_file()

    # 3. Reopening in a brand-new store recovers all 7 original + 1 appended event intact
    store2 = JsonlSessionStore(sessions_root)
    reopened = store2.open(sid_flat)
    assert reopened is not None
    assert len(reopened.events) == 8
    assert reopened.events[4].type == "tool/result"
    assert reopened.events[7].type == "turn/start"
    assert reopened.events[7].data.turn == 2
    store2.close()
