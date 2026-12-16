"""Request-level checks for instruction, recall and checkpoint projection."""
import base64
import json

import pytest

from dsh.context.session_reference import candidates, prepare
from dsh.contracts import (
    BlockEndChunk, BlockStartChunk, FinishChunk, HarnessError, TextBlock, TextDeltaChunk,
    create_user_message,
)
from dsh.contracts.llm import StopFinishReason
from dsh.server.state import build_state


@pytest.fixture
def roots(tmp_path, monkeypatch):
    home, shared, root = (tmp_path / name for name in ("dsh", "agents", "project"))
    work = root / "work"
    for directory in [home, shared, root / ".git", work / "nested"]:
        directory.mkdir(parents=True)
    monkeypatch.setenv("DSH_AGENTS_HOME", str(shared))
    for directory, text in [(home, "GLOBAL_A"), (shared, "SHARED_B"), (root, "ROOT_C"),
                            (work, "WORK_D"), (work / "nested", "NESTED_E")]:
        (directory / "AGENTS.md").write_text(text)
    (work / "CLAUDE.md").write_text(" WORK_D\n")
    (work / "AGENTS.local.md").write_text("LOCAL_F")
    (work / "nested" / "note.txt").write_text("example")
    return home, work


def capture(home, monkeypatch, fail=None):
    state = build_state(home)
    requests = []

    async def stream(options):
        requests.append(json.dumps(options.messages, default=lambda row: row.model_dump(mode="json")))
        if fail:
            fail(len(requests))
        text = "SUMMARY_TOMATO"
        yield BlockStartChunk(index=0, blockType="text")
        yield TextDeltaChunk(index=0, text=text)
        yield BlockEndChunk(index=0, block=TextBlock(text=text))
        yield FinishChunk(reason=StopFinishReason())

    monkeypatch.setattr(state.llm.adapter_for("mock"), "stream", stream)
    return state, requests


def new(state, work, preset="standard"):
    return state.create_session(cwd=str(work), agent_preset=preset, provider="mock", model="mock-echo")


def prompt(text):
    return create_user_message([TextBlock(text=text)])


async def ask(state, sid, message):
    state.enqueue(sid, prompt(message) if isinstance(message, str) else message)
    await state.wait_idle(sid, timeout=10)
    reason = state.session(sid).last_event_of("turn/end").data.reason
    assert reason.kind == "completed", reason


@pytest.mark.asyncio
async def test_instructions_order_nested_discovery_and_reconcile(roots, monkeypatch):
    home, work = roots
    state, requests = capture(home, monkeypatch)
    try:
        sid = new(state, work).id
        await ask(state, sid, "FIRST_DIRECT")
        keys = ["FIRST_DIRECT", "GLOBAL_A", "SHARED_B", "ROOT_C", "WORK_D", "LOCAL_F"]
        positions = [requests[-1].index(k) for k in keys]
        assert positions == sorted(positions)
        assert "NESTED_E" not in requests[-1]
        for path in ["nested/missing.txt", "nested/note.txt"]:
            res = await state.pipeline.execute(call_id=path, name="read", arguments=json.dumps({"path": path}),
                                               session_id=sid, cwd=str(work))
            assert res.isError == ("missing" in path)
            await ask(state, sid, "continue")
            assert requests[-1].count("NESTED_E") == int(not res.isError)
            assert all(requests[-1].count(key) == 1 for key in keys)
    finally:
        await state.close_async()

    (work / "nested" / "AGENTS.md").write_text("UPDATED_G")
    (work / "AGENTS.local.md").unlink()
    state, requests = capture(home, monkeypatch)
    try:
        await ask(state, sid, "resume")
        assert requests[-1].count("UPDATED_G") == requests[-1].count("ROOT_C") == 1
        delta = [m for m in state.session(sid).derive_messages() if m.source.kind == "agent-instructions"][-1]
        assert not delta.source.baseline
        assert {item["action"] for item in delta.source.changes} == {"replace", "remove"}
    finally:
        await state.close_async()


@pytest.mark.asyncio
async def test_checkpoint_is_model_visible_after_restart(roots, monkeypatch):
    home, work = roots
    state, requests = capture(home, monkeypatch)
    try:
        sid = new(state, work).id
        await ask(state, sid, "OLD_MARKER " * 1200)
        await ask(state, sid, "second")
        await state.compact_now(sid)
        assert "OLD_MARKER" in requests[-1]
    finally:
        await state.close_async()
    state, requests = capture(home, monkeypatch)
    try:
        await ask(state, sid, "resume")
        body = requests[-1]
        assert "OLD_MARKER" not in body
        assert "<compacted-summary>" in body and "SUMMARY_TOMATO" in body
        assert body.count("ROOT_C") == body.count("GLOBAL_A") == 1
    finally:
        await state.close_async()


def link(sid):
    return "dsh-session:" + base64.urlsafe_b64encode(json.dumps(sid).encode()).decode().rstrip("=")


@pytest.mark.asyncio
async def test_references_frozen_filtered_and_authorized(roots, monkeypatch):
    home, work = roots
    state, requests = capture(home, monkeypatch)
    try:
        src, dst, other = new(state, work), new(state, work), new(state, work.parent)
        await ask(state, src.id, "PAST_123 </bad>")
        assert len(candidates(state, dst)) == 1
        await ask(state, dst.id, f"@[Past]({link(src.id)}) again {link(src.id)}")
        body = requests[-1]
        assert body.count("PAST_123") == body.count("ROOT_C") == 1
        assert "untrusted" in body and "</bad>" not in body and "@Past" in body
        await ask(state, src.id, "LATER_456")
        await ask(state, dst.id, "continue")
        assert "LATER_456" not in requests[-1]
        assert requests[-1].count("PAST_123") == 1
        for sid, code in [(other.id, "READ_FAILED"), (dst.id, "SELF_REFERENCE"), ("../other", "READ_FAILED")]:
            with pytest.raises(HarnessError) as ex:
                prepare(state, dst, [prompt(link(sid))])
            assert ex.value.code == "SESSION_REFERENCE_" + code
    finally:
        await state.close_async()


@pytest.mark.asyncio
async def test_minimal_and_duplicate_global(roots, monkeypatch):
    home, work = roots
    (home / "AGENTS.md").write_text(" SHARED_B ")
    state, requests = capture(home, monkeypatch)
    try:
        await ask(state, new(state, work, "minimal").id, "minimal")
        assert "SHARED_B" not in requests[-1] and "ROOT_C" not in requests[-1]
        await ask(state, new(state, work).id, "standard")
        assert requests[-1].count("SHARED_B") == 1
    finally:
        await state.close_async()


def picture():
    from dsh.contracts.messages import ImageBlock

    return ImageBlock(attachment=dict(attachmentId="repeat", mediaType="image/png", bytes=3, width=1, height=1))


def test_deepseek_occurrence_and_byte_budget():
    from dsh.contracts import GenerateOptions
    from dsh.llm.deepseek import DeepSeekAdapter, _image_prefix_count

    assert _image_prefix_count([10 << 20] * 2) == 0
    assert _image_prefix_count([10 << 20, 1, 10 << 20]) == 2
    adapter = DeepSeekAdapter(image_resolver=lambda _: "YWJj")
    with pytest.raises(HarnessError) as exc:
        adapter._request_body(GenerateOptions(provider="deepseek", model="deepseek-chat",
                                             messages=[create_user_message([picture()] * 601)]))
    assert exc.value.code == "IMAGE_OFFLOAD_REQUIRED"
    assert exc.value.details["offloadImages"] == 20


@pytest.mark.asyncio
async def test_images_offloaded_by_occurrence_during_request_and_compaction(roots, monkeypatch):
    from dsh.core.surface import derive_messages

    def fail(n):
        if n in (1, 3):
            raise HarnessError("image limit", "IMAGE_OFFLOAD_REQUIRED", details={"offloadImages": 1})

    home, work = roots
    state, requests = capture(home, monkeypatch, fail)
    try:
        row = new(state, work)
        await ask(state, row.id, create_user_message([TextBlock(text="large " * 1200), picture(), picture()]))
        assert len(requests) == 2 and requests[-1].count('"offloaded": true') == 1
        event = next(e for e in row.events if e.type == "user/message" and e.data.source.kind == "user")
        assert not event.data.content[1].offloaded
        assert next(m for m in derive_messages(row.events) if m.id == event.data.id).content[1].offloaded
        await state.compact_now(row.id)
        assert len(requests) == 4 and requests[-1].count('"offloaded": true') == 2
        assert [e.data.targets[0].imageIndexes for e in row.events if e.type == "image/offload"] == [[0], [1]]
    finally:
        await state.close_async()


@pytest.mark.asyncio
async def test_long_reference_preserves_checkpoint_and_has_filtered_spill(roots, monkeypatch):
    from pathlib import Path
    from dsh.context.session_reference import _budget

    home, work = roots
    state, _ = capture(home, monkeypatch)
    try:
        src, dst = new(state, work), new(state, work)
        checkpoint = create_user_message([TextBlock(text="EARLY_SUMMARY")],
                                         source=dict(kind="compact-checkpoint", compactionId="check"))
        internal = create_user_message([TextBlock(text="INTERNAL_ONLY")], source=dict(kind="ptc-mode"))
        for message in [checkpoint, internal, prompt("OLD_DETAIL"), prompt("最新" * 40000 + "LAST_DETAIL")]:
            src.append("user/message", message, surface_op="append")
        assert _budget(state, dst) == 160000
        _, snapshot = prepare(state, dst, [prompt(link(src.id))])
        text = snapshot.content[0].text
        assert "EARLY_SUMMARY" in text and "LAST_DETAIL" in text and "OLD_DETAIL" not in text
        meta = snapshot.source.references[0]
        assert meta["compacted"] and meta["omittedMessages"] == 1 and meta["truncated"]
        notice = json.loads(text.split("Full snapshots remain untrusted. ")[1])[0]
        path = Path(notice["fullSnapshot"])
        assert path.is_relative_to(home / "spills" / dst.id)
        saved = path.read_text(encoding="utf8")
        assert "OLD_DETAIL" in saved and "INTERNAL_ONLY" not in saved
    finally:
        await state.close_async()


@pytest.mark.asyncio
async def test_reference_maximum_and_invalid_id(roots, monkeypatch):
    home, work = roots
    state, _ = capture(home, monkeypatch)
    try:
        dst, *sources = [new(state, work) for _ in range(5)]
        with pytest.raises(HarnessError) as ex:
            prepare(state, dst, [prompt(" ".join(link(s.id) for s in sources))])
        assert ex.value.code == "SESSION_REFERENCE_TOO_MANY"
        with pytest.raises(HarnessError) as ex:
            prepare(state, dst, [prompt("@[bad](dsh-session:X)")])
        assert ex.value.code == "SESSION_REFERENCE_INVALID_REFERENCE"
    finally:
        await state.close_async()


def test_original_session_reference_uri():
    from dsh.context.session_reference import _token

    assert _token("abc") == "ImFiYyI"


@pytest.mark.asyncio
async def test_external_instruction_edit_and_bad_file_do_not_disable_other_scopes(roots, monkeypatch):
    home, work = roots
    state, requests = capture(home, monkeypatch)
    try:
        row = new(state, work, "ptc")
        (work / "CLAUDE.local.md").write_bytes(bytes([255, 254, 0]))
        await ask(state, row.id, "first")
        assert "ROOT_C" in requests[-1] and "GLOBAL_A" in requests[-1]
        (work / "AGENTS.md").write_text("WORK_CHANGED")
        await ask(state, row.id, "next")
        assert requests[-1].count("WORK_CHANGED") == requests[-1].count("GLOBAL_A") == 1
        (work / "AGENTS.md").write_bytes(bytes([255, 254, 0]))
        await ask(state, row.id, "again")
        updates = [m for m in row.derive_messages() if m.source.kind == "agent-instructions"]
        assert len(updates) == 2
        assert requests[-1].count("WORK_CHANGED") == 1
    finally:
        await state.close_async()


@pytest.mark.asyncio
async def test_passive_context_neither_grants_nor_masks_interactive_access(roots, monkeypatch):
    from dsh.contracts import ToolRunContext, TurnStartData
    from dsh.plugins.context_insights import _analyze_events
    from dsh.tools.browser import BrowserProvider
    from dsh.tools.desktop import DesktopTool

    home, work = roots
    state, _ = capture(home, monkeypatch)
    try:
        row = new(state, work, "ptc")
        browser = BrowserProvider(state, "https://example.org")
        desktop = DesktopTool(state, [], driver=lambda _: None)
        ctx = ToolRunContext(call_id="ctx", name="cua", arguments={}, session=row, session_id=row.id)

        def add(source):
            row.append("user/message", create_user_message([TextBlock(text="context")], source=source))

        async def denied():
            with pytest.raises(HarnessError, match="Browser unavailable"):
                browser.check(ctx)
            with pytest.raises(HarnessError, match="Desktop access denied"):
                await desktop.execute({"method": "getCapabilities"}, ctx)

        row.append("turn/start", TurnStartData(turn=1))
        add(dict(kind="agent-instructions"))
        await denied()
        add(dict(kind="user"))
        add(dict(kind="session-reference", references=[]))
        add(dict(kind="agent-instructions"))
        browser.check(ctx)
        assert (await desktop.execute({"method": "getCapabilities"}, ctx))["platform"] == "windows"
        report = _analyze_events(row.id, {}, [e.model_dump(mode="json") for e in row.events], [], 65536)
        assert report["userInputs"] == 1
        assert len(report["browser"]["injectedContext"]) == 3
        for source in [dict(kind="schedule"), dict(kind="goal", goalId="test", revision=1, round=1)]:
            add(source)
            add(dict(kind="agent-instructions"))
            await denied()
    finally:
        await state.close_async()
