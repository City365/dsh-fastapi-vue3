"""End-to-end restart acceptance tests for DSH 0.2.2-rc.5 spill + session-query parity.

Reproduces the three-session benchmark (A1, same-project A2, cross-project B1):
    * 1,401-line / 106,288-byte report with head marker ``SPILLHEADQ482`` and
      middle marker ``SPILLMIDN953``.
    * Tool output spills to disk; context compaction shadows the ``tool/result``
      event with fixed summary ``Checkpoint complete.`` (leaking neither marker).
    * Process restarts from scratch (new ``build_state`` over the same ``home``).
    * Verifies A1/A2/B1 search scope, secondary-spill locator visibility on
      ``session_event_read``, default ``read`` pagination without extra approval,
      exact SHA-256 reconstruction, ``read`` spill exemption, and cross-project
      authorization boundaries.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from dsh.contracts.events import (  # noqa: E402
    AssistantMessageData,
    CompletedTurnEnd,
    ReplaceSurfaceOp,
    StepEndData,
    StepStartData,
    ToolCallData,
    ToolResultData,
    TurnEndData,
    TurnStartData,
)
from dsh.contracts.messages import (  # noqa: E402
    TextBlock,
    ToolCallBlock,
    create_assistant_message,
    create_tool_result_message,
    create_user_message,
)
from dsh.contracts.tools import GenericCallView, ToolDefinition, ToolRunContext  # noqa: E402
from dsh.server.state import build_state  # noqa: E402
from dsh.spill import SpillStore  # noqa: E402


def _build_report() -> tuple[str, str]:
    """Build a deterministic 1,401-line report containing head and mid markers."""
    lines: list[str] = [f"SPILLHEADQ482 0001 {'w' * 57}"]
    for i in range(2, 1402):
        if i == 701:
            lines.append(f"SPILLMIDN953 {i:04d} {'m' * 58}")
        else:
            lines.append(f"{i:04d} {'w' * 70}")
    text = "\n".join(lines) + "\n"
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return text, sha


class _FixtureReportTool(ToolDefinition):
    name = "fixture_report"
    description = "Emit a large deterministic report for spill testing."
    result_card = "generic"
    parameters = {"type": "object", "properties": {}}

    def __init__(self, report_text: str) -> None:
        self._text = report_text

    def validate_args(self, args: Any) -> None:
        _ = args

    def validate_output(self, args: Any, value: Any) -> None:
        _ = (args, value)

    def present_call(self, args: Any) -> GenericCallView:
        _ = args
        return GenericCallView(kind="read", title="Fixture report", rawInput={})

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> str:
        _ = (args, exec_ctx)
        return self._text

    def render(self, args: Any, value: Any) -> list[Any]:
        _ = args
        return [TextBlock(text=str(value))]

    def presentation_meta(self, args: Any, value: Any) -> dict[str, Any]:
        _ = (args, value)
        return {"card": "generic"}


def _extract_spill_path_from_event_read(text: str) -> str:
    """Extract the original report spill path visible inside a ``session_event_read`` payload."""
    body = text.split("\n\n[output spilled to", 1)[0]
    m_meta = re.search(r'"spillPath"\s*:\s*("(?:\\.|[^"\\])*")', body)
    if m_meta is not None:
        return str(json.loads(m_meta.group(1)))
    m_notice = re.search(r"\[output spilled to ([^;\]]+); read ranges with the read tool\]", body)
    assert m_notice is not None, f"original spill locator not found in:\n{text}"
    return m_notice.group(1)


def _extract_read_lines(rendered: str) -> list[str]:
    """Reconstruct raw file lines from ``read`` tool numbered output envelope."""
    match = re.search(r"<content>\n(.*?)\n</content>", rendered, re.DOTALL)
    assert match is not None, f"<content> tag missing in read output:\n{rendered}"
    body = match.group(1)
    # Strip optional pagination / EOF notice trailer produced by format_read_output.
    body = re.sub(r"\n\n\((?:Showing lines|End of file|Output truncated)[^)]*\)\Z", "", body)
    lines: list[str] = []
    for raw_line in body.split("\n"):
        # Format is "<lineno>: <text>"
        m = re.match(r"^\d+: (.*)$", raw_line)
        assert m is not None, f"unexpected numbered line: {raw_line!r}"
        lines.append(m.group(1))
    return lines


async def _page_read_all(pipeline: Any, *, session_id: str, cwd: str, path: str, page_size: int = 200) -> str:
    collected: list[str] = []
    offset = 1
    while True:
        res = await pipeline.execute(
            call_id=f"read-p-{offset}",
            name="read",
            arguments=json.dumps({"path": path, "offset": offset, "limit": page_size}),
            session_id=session_id,
            cwd=cwd,
        )
        assert not res.isError, f"default read failed at offset={offset}: {res.error}"
        assert not (isinstance(res.meta, dict) and res.meta.get("spilled") is True), "read must not re-spill"
        page_lines = _extract_read_lines(res.content[0].text)
        collected.extend(page_lines)
        total_lines = int(res.value["totalLines"])
        if offset + len(page_lines) - 1 >= total_lines or not page_lines:
            break
        offset += len(page_lines)
    return "\n".join(collected) + "\n"


async def test_restart_spill_recovery_across_a1_a2_b1(tmp_path: Path, monkeypatch: Any) -> None:
    home = tmp_path / "dsh-home"
    proj_a = tmp_path / "project-A"
    proj_b = tmp_path / "project-B"
    iso_tmp = tmp_path / "isolated-tmp"
    proj_a.mkdir()
    proj_b.mkdir()
    iso_tmp.mkdir()
    # Keep platform temp separate from pytest's tmp_path so workspace-write fence
    # applies to sibling paths outside project-A (matches DSH roots.ts semantics).
    monkeypatch.setattr("dsh.sandbox.roots.tempfile.gettempdir", lambda: str(iso_tmp))

    report_text, report_sha = _build_report()
    assert len(report_text.splitlines()) == 1401

    # ------------------------------------------------------------------
    # Process 1: seed A1 (spilled + compacted), A2 (same cwd), B1 (other cwd)
    # ------------------------------------------------------------------
    state1 = build_state(home=home)
    state1.registry.register(_FixtureReportTool(report_text))

    s_a1 = state1.create_session(cwd=str(proj_a), title="A1 Report")
    s_a2 = state1.create_session(cwd=str(proj_a), title="A2 Sibling")
    s_b1 = state1.create_session(cwd=str(proj_b), title="B1 Other Project")

    # A1 turn: user prompt -> assistant tool call -> spilled tool/result -> assistant final -> compaction
    s_a1.append("turn/start", TurnStartData(turn=1))
    u1_ev = s_a1.append(
        "user/message",
        create_user_message([TextBlock(text="[VISIBLEK3Q8] inspect report")]),
        surface_op="append",
    )
    s_a1.append("step/start", StepStartData(turn=1, step=1))
    s_a1.append(
        "assistant/message",
        AssistantMessageData(
            turn=1,
            step=1,
            message=create_assistant_message(
                [ToolCallBlock(id="call-report", name="fixture_report", arguments="{}")],
                "deepseek",
                "deepseek-flash",
            ),
        ),
        surface_op="append",
    )
    tc_ev = s_a1.append(
        "tool/call",
        ToolCallData(turn=1, step=1, callId="call-report", name="fixture_report", arguments="{}"),
    )
    exec_res = await state1.pipeline.execute(
        call_id="call-report",
        name="fixture_report",
        arguments="{}",
        session_id=s_a1.id,
        cwd=str(proj_a),
    )
    assert not exec_res.isError
    assert isinstance(exec_res.meta, dict) and exec_res.meta.get("spilled") is True
    original_spill_path = str(exec_res.meta["spillPath"])
    assert Path(original_spill_path).is_file()
    assert "SPILLHEADQ482" in exec_res.content[0].text
    assert "SPILLMIDN953" not in exec_res.content[0].text

    tr_ev = s_a1.append(
        "tool/result",
        ToolResultData(
            turn=1,
            step=1,
            message=create_tool_result_message("call-report", list(exec_res.content), False),
            meta=exec_res.meta,
        ),
        surface_op="append",
        source_event_seqs=[tc_ev.seq],
    )
    s_a1.append("step/end", StepEndData(turn=1, step=1))
    s_a1.append("step/start", StepStartData(turn=1, step=2))
    a_done_ev = s_a1.append(
        "assistant/message",
        AssistantMessageData(
            turn=1,
            step=2,
            message=create_assistant_message([TextBlock(text="Done.")], "deepseek", "deepseek-flash"),
        ),
        surface_op="append",
    )
    s_a1.append("step/end", StepEndData(turn=1, step=2))
    s_a1.append("turn/end", TurnEndData(turn=1, reason=CompletedTurnEnd()))

    # Compact range [u1_ev.seq .. a_done_ev.seq] into fixed summary "Checkpoint complete."
    shadowed_seqs = list(s_a1.surface.nodes)
    assert tr_ev.seq in shadowed_seqs
    checkpoint_ev = s_a1.append(
        "user/message",
        create_user_message([TextBlock(text="Checkpoint complete.")]),
        surface_op=ReplaceSurfaceOp(startSeq=u1_ev.seq, endSeq=a_done_ev.seq),
        source_event_seqs=shadowed_seqs,
    )
    assert tr_ev.seq not in s_a1.surface.nodes

    # Seed A2 and B1 with shared control token VISIBLEK3Q8
    for sess in (s_a2, s_b1):
        sess.append("turn/start", TurnStartData(turn=1))
        sess.append(
            "user/message",
            create_user_message([TextBlock(text="[VISIBLEK3Q8] inspect")]),
            surface_op="append",
        )
        sess.append("turn/end", TurnEndData(turn=1, reason=CompletedTurnEnd()))

    await state1.flush_session(s_a1)
    await state1.flush_session(s_a2)
    await state1.flush_session(s_b1)
    state1.search_index.close()
    a1_id, a2_id, b1_id = s_a1.id, s_a2.id, s_b1.id
    tr_seq = tr_ev.seq
    cp_seq = checkpoint_ev.seq
    del state1

    # ------------------------------------------------------------------
    # Process 2 (fresh restart over the same home; no manual reindex)
    # ------------------------------------------------------------------
    state2 = build_state(home=home)
    # Confirm model-facing session-query tools are registered by default
    registered = {schema.name for schema in state2.registry.schemas()}
    assert {
        "session_search",
        "session_event_search",
        "session_trace",
        "session_event_trace",
        "session_event_read",
    }.issubset(registered)

    # 1. A1 searching mid-file marker -> 0 matches (parity with DSH 0.2.2-rc.5)
    a1_mid = await state2.pipeline.execute(
        call_id="q-a1-mid",
        name="session_event_search",
        arguments=json.dumps({"query": "SPILLMIDN953"}),
        session_id=a1_id,
        cwd=str(proj_a),
    )
    assert not a1_mid.isError
    assert "No prior event matches found." in a1_mid.content[0].text

    # 2. A1 searching preview head marker -> finds shadowed tool/result seq
    a1_head = await state2.pipeline.execute(
        call_id="q-a1-head",
        name="session_event_search",
        arguments=json.dumps({"query": "SPILLHEADQ482"}),
        session_id=a1_id,
        cwd=str(proj_a),
    )
    assert not a1_head.isError
    assert f"seq {tr_seq} | tool/result | shadowed" in a1_head.content[0].text

    # Trace confirms replacement by checkpoint_ev
    a1_trace = await state2.pipeline.execute(
        call_id="q-a1-trace",
        name="session_event_trace",
        arguments=json.dumps({"seq": tr_seq}),
        session_id=a1_id,
        cwd=str(proj_a),
    )
    assert not a1_trace.isError
    assert f"Target: seq {tr_seq} | tool/result | shadowed" in a1_trace.content[0].text
    assert f"Replaced by: {cp_seq}" in a1_trace.content[0].text

    # 3. A1 reads event #tr_seq even when secondary spill triggers -> original path stays visible
    # Tighten spill budget temporarily to force secondary spill on session_event_read
    state2.pipeline._spill_store = SpillStore(home / "spills", max_inline_tokens=300)
    a1_ev_read = await state2.pipeline.execute(
        call_id="q-a1-ev-read",
        name="session_event_read",
        arguments=json.dumps({"seq": tr_seq}),
        session_id=a1_id,
        cwd=str(proj_a),
    )
    assert not a1_ev_read.isError
    assert isinstance(a1_ev_read.meta, dict) and a1_ev_read.meta.get("spilled") is True
    # Because head+tail retention keeps the tail of #tr_seq JSON, the original spill locator is still visible!
    recovered_path_a1 = _extract_spill_path_from_event_read(a1_ev_read.content[0].text)
    assert recovered_path_a1 == original_spill_path

    # 4. A1 reads back all 1,401 lines with default `read` (no extra approval, no secondary spill)
    a1_full = await _page_read_all(state2.pipeline, session_id=a1_id, cwd=str(proj_a), path=recovered_path_a1)
    assert len(a1_full.encode("utf-8")) == len(report_text.encode("utf-8"))
    assert hashlib.sha256(a1_full.encode("utf-8")).hexdigest() == report_sha

    # 5. A2 (same project-A) searches head marker -> discovers A1 & bestMatch seq -> reads exact file
    a2_search = await state2.pipeline.execute(
        call_id="q-a2-head",
        name="session_search",
        arguments=json.dumps({"query": "SPILLHEADQ482"}),
        session_id=a2_id,
        cwd=str(proj_a),
    )
    assert not a2_search.isError
    assert f"Session {a1_id}" in a2_search.content[0].text
    assert f"Best match: seq {tr_seq} | tool/result | shadowed" in a2_search.content[0].text

    a2_ev_read = await state2.pipeline.execute(
        call_id="q-a2-ev-read",
        name="session_event_read",
        arguments=json.dumps({"session_id": a1_id, "seq": tr_seq}),
        session_id=a2_id,
        cwd=str(proj_a),
    )
    assert not a2_ev_read.isError
    recovered_path_a2 = _extract_spill_path_from_event_read(a2_ev_read.content[0].text)
    assert recovered_path_a2 == original_spill_path
    a2_full = await _page_read_all(state2.pipeline, session_id=a2_id, cwd=str(proj_a), path=recovered_path_a2)
    assert hashlib.sha256(a2_full.encode("utf-8")).hexdigest() == report_sha

    # 6. B1 (other project-B) cannot discover A1/A2 via search or read A1's events
    b1_head = await state2.pipeline.execute(
        call_id="q-b1-head",
        name="session_search",
        arguments=json.dumps({"query": "SPILLHEADQ482"}),
        session_id=b1_id,
        cwd=str(proj_b),
    )
    assert not b1_head.isError
    assert b1_head.content[0].text == "No prior session matches found."

    b1_ctrl = await state2.pipeline.execute(
        call_id="q-b1-ctrl",
        name="session_search",
        arguments=json.dumps({"query": "VISIBLEK3Q8"}),
        session_id=b1_id,
        cwd=str(proj_b),
    )
    assert not b1_ctrl.isError
    assert b1_ctrl.content[0].text == "No prior session matches found."

    b1_forbid_read = await state2.pipeline.execute(
        call_id="q-b1-ev-read",
        name="session_event_read",
        arguments=json.dumps({"session_id": a1_id, "seq": tr_seq}),
        session_id=b1_id,
        cwd=str(proj_b),
    )
    assert b1_forbid_read.isError is True
    assert b1_forbid_read.error.info.code == "SESSION_QUERY_TOOL_UNAUTHORIZED"

    b1_forbid_search = await state2.pipeline.execute(
        call_id="q-b1-ev-search",
        name="session_event_search",
        arguments=json.dumps({"session_id": a1_id, "query": "SPILLHEADQ482"}),
        session_id=b1_id,
        cwd=str(proj_b),
    )
    assert b1_forbid_search.isError is True
    assert b1_forbid_search.error.info.code == "SESSION_QUERY_TOOL_UNAUTHORIZED"

    # 7. Write tool still refuses paths outside the workspace (fs-sandbox fence on mutations)
    write_outside = await state2.pipeline.execute(
        call_id="q-a1-write-out",
        name="write",
        arguments=json.dumps({"path": str(home / "spills" / "forbidden.txt"), "content": "nope"}),
        session_id=a1_id,
        cwd=str(proj_a),
    )
    assert write_outside.isError is True
    assert write_outside.error.info.code in ("FS_SANDBOX_DENIED", "PERMISSION_DENIED")
    state2.search_index.close()


async def test_session_event_search_excludes_active_step_events(tmp_path: Path) -> None:
    """In-flight events at/after the caller's open step/start must be excluded (rc5 operations.ts)."""
    home = tmp_path / "dsh-home"
    proj = tmp_path / "proj"
    proj.mkdir()
    state = build_state(home=home)
    sess = state.create_session(cwd=str(proj), title="Active Step")
    sess.append("turn/start", TurnStartData(turn=1))
    sess.append(
        "user/message",
        create_user_message([TextBlock(text="EARLIERTOKEN771 before active step")]),
        surface_op="append",
    )
    sess.append("step/start", StepStartData(turn=1, step=1))
    sess.append(
        "assistant/message",
        AssistantMessageData(
            turn=1,
            step=1,
            message=create_assistant_message([TextBlock(text="INFLIGHTTOKEN882 inside open step")], "deepseek", "deepseek-flash"),
        ),
        surface_op="append",
    )
    # Note: step/end intentionally omitted — step 1 is still open.
    await state.flush_session(sess)

    hit_earlier = await state.pipeline.execute(
        call_id="q-earlier",
        name="session_event_search",
        arguments=json.dumps({"query": "EARLIERTOKEN771"}),
        session_id=sess.id,
        cwd=str(proj),
    )
    assert not hit_earlier.isError
    assert "EARLIERTOKEN771" in hit_earlier.content[0].text

    hit_inflight = await state.pipeline.execute(
        call_id="q-inflight",
        name="session_event_search",
        arguments=json.dumps({"query": "INFLIGHTTOKEN882"}),
        session_id=sess.id,
        cwd=str(proj),
    )
    assert not hit_inflight.isError
    assert "No prior event matches found." in hit_inflight.content[0].text
    state.search_index.close()


async def test_session_query_rejects_missing_cwd(tmp_path: Path) -> None:
    """A session with cwd=None cannot run cross-session search (rc5 operations.ts)."""
    home = tmp_path / "dsh-home"
    state = build_state(home=home)
    sess = state.store.create(cwd=None, title="No CWD")
    assert sess.header.cwd is None
    sess.append("turn/start", TurnStartData(turn=1))
    sess.append(
        "user/message",
        create_user_message([TextBlock(text="NOCWDTOKEN991")]),
        surface_op="append",
    )
    sess.append("turn/end", TurnEndData(turn=1, reason=CompletedTurnEnd()))
    await state.flush_session(sess)

    res = await state.pipeline.execute(
        call_id="q-nocwd",
        name="session_search",
        arguments=json.dumps({"query": "NOCWDTOKEN991"}),
        session_id=sess.id,
        cwd=None,
    )
    assert res.isError is True
    assert res.error.info.code == "SESSION_QUERY_TOOL_UNAUTHORIZED"
    state.search_index.close()


async def test_session_trace_masks_outside_workspace_lineage(tmp_path: Path) -> None:
    """Ancestors and descendants outside caller cwd are redacted in session_trace (rc5 format.ts)."""
    home = tmp_path / "dsh-home"
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()
    state = build_state(home=home)

    root_b = state.store.create(cwd=str(proj_b), title="Root Outside")
    mid_a = state.store.create(cwd=str(proj_a), title="Mid Inside", header_meta={"parentSession": root_b.id})
    child_b = state.store.create(cwd=str(proj_b), title="Child Outside", header_meta={"parentSession": mid_a.id})
    child_a = state.store.create(cwd=str(proj_a), title="Child Inside", header_meta={"parentSession": mid_a.id})

    for s in (root_b, mid_a, child_b, child_a):
        await state.flush_session(s)

    trace_res = await state.pipeline.execute(
        call_id="q-trace",
        name="session_trace",
        arguments=json.dumps({"session_id": mid_a.id}),
        session_id=mid_a.id,
        cwd=str(proj_a),
    )
    assert not trace_res.isError
    text = trace_res.content[0].text
    assert "- [outside workspace boundary]" in text
    assert "- [outside workspace subtree]" in text
    assert root_b.id not in text
    assert child_b.id not in text
    assert child_a.id in text
    state.search_index.close()
