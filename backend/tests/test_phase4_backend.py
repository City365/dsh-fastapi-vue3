"""Phase 4 backend tests: permissions, ask_user_question, plan mode, slash commands,
local attachment store, and Phase 4 REST routes.
"""

from __future__ import annotations

import asyncio
import base64
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dsh.attachment import AttachmentStore, detect_image_dimensions
from dsh.commands import SlashCommandRegistry
from dsh.contracts import HarnessError, ToolRunContext
from dsh.interaction import AskUserQuestionManager, AskUserQuestionTool
from dsh.plan import EnterPlanModeTool, ExitPlanModeTool, PlanManager
from dsh.sandbox import PermissionManager, classify_tool_action
from dsh.server.routes_phase4 import router as phase4_router


def _make_png(width: int, height: int) -> bytes:
    """Build a minimal valid PNG binary with exact pixel dimensions."""

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _make_gif(width: int, height: int) -> bytes:
    """Build a minimal valid GIF89a header with exact pixel dimensions."""
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00;"


def _make_jpeg(width: int, height: int) -> bytes:
    """Build a minimal JPEG byte sequence containing a SOF0 frame header."""
    # SOF0 payload: precision(1) + height(2) + width(2) + components(1) + comp_spec(3)
    sof_body = struct.pack(">BHHB", 8, height, width, 1) + b"\x01\x11\x00"
    sof_seg = b"\xff\xc0" + struct.pack(">H", len(sof_body) + 2) + sof_body
    return b"\xff\xd8" + sof_seg + b"\xff\xd9"


def _make_webp_vp8x(width: int, height: int) -> bytes:
    """Build a minimal WebP VP8X container with exact dimensions."""
    vp8x_payload = (
        b"\x00\x00\x00\x00"
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    chunk = b"VP8X" + struct.pack("<I", len(vp8x_payload)) + vp8x_payload
    riff_body = b"WEBP" + chunk
    return b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body


# ---------------------------------------------------------------------------
# 1. PermissionManager & Policy Classification
# ---------------------------------------------------------------------------


def test_classify_tool_action() -> None:
    for tool in (
        "read",
        "read_image",
        "glob",
        "grep",
        "todo_write",
        "ask_user_question",
        "enter_plan_mode",
        "exit_plan_mode",
    ):
        assert classify_tool_action(tool, {}) == "read"

    for tool in ("write", "edit", "apply_patch"):
        assert classify_tool_action(tool, {}) == "write"

    for tool in ("web_search", "web_fetch"):
        assert classify_tool_action(tool, {}) == "network"

    assert classify_tool_action("bash", {"command": "ls"}) == "execute"
    assert classify_tool_action("custom_shell_tool", {}) == "execute"


def test_permission_presets_and_plan_mode_blocking(tmp_path: Path) -> None:
    mgr = PermissionManager(home=tmp_path)
    sid = "sess-perm-1"

    # Default preset: workspace-write (sandbox enforcement happens inside tool capabilities;
    # evaluate_policy enforces deterministic plan-mode blocking).
    assert mgr.get_preset(sid) == "workspace-write"
    assert mgr.check_policy(sid, "read", {}) == "allow"
    assert mgr.check_policy(sid, "write", {"path": "a.py"}) == "allow"
    assert mgr.check_policy(sid, "web_search", {}) == "allow"
    assert mgr.check_policy(sid, "bash", {"command": "pytest"}) == "allow"

    # read-only preset persists across manager reloads
    mgr.set_preset(sid, "read-only")
    reloaded = PermissionManager(home=tmp_path)
    assert reloaded.get_preset(sid) == "read-only"

    # danger-full-access preset
    mgr.set_preset(sid, "danger-full-access")
    assert mgr.get_preset(sid) == "danger-full-access"

    # Plan mode blocks non-plan writes and bash even under danger-full-access
    plan_file = tmp_path / "sessions" / sid / "plan.md"
    assert mgr.check_policy(sid, "read", {"path": "a.py"}, plan_mode=True, plan_path=plan_file) == "allow"
    assert (
        mgr.check_policy(
            sid,
            "write",
            {"path": str(plan_file)},
            plan_mode=True,
            plan_path=plan_file,
        )
        == "allow"
    )
    eval_write = mgr.evaluate_policy(
        sid,
        "write",
        {"path": str(tmp_path / "src.py")},
        plan_mode=True,
        plan_path=plan_file,
    )
    assert eval_write.outcome == "deny"
    assert "plan mode" in eval_write.reason.lower()

    eval_exec = mgr.evaluate_policy(
        sid,
        "bash",
        {"command": "echo hi"},
        plan_mode=True,
        plan_path=plan_file,
    )
    assert eval_exec.outcome == "deny"
    assert "plan mode" in eval_exec.reason.lower()


def test_permission_async_approval_flow() -> None:
    async def _run() -> None:
        mgr = PermissionManager()
        sid = "sess-apr"
        events: list[dict[str, Any]] = []
        unsub = mgr.subscribe(events.append)

        # 1. allow_once resolves to allowed-once (one-shot only)
        task_once = asyncio.create_task(
            mgr.request_approval(sid, "call-1", "bash", {"command": "echo 1"}, reason="needs shell")
        )
        await asyncio.sleep(0)
        pending = mgr.list_pending(sid)
        assert len(pending) == 1
        assert pending[0]["toolName"] == "bash"
        mgr.resolve(sid, pending[0]["id"], "allow_once", note="ok once")
        dec_once = await task_once
        assert dec_once.allowed is True
        assert dec_once.decision == "allow_once"
        assert dec_once.outcome == "allowed-once"
        assert dec_once.note == "ok once"

        # 2. allow_session is rejected with INVALID_DECISION (DSH 0.2.2-rc.5 parity #26)
        task_invalid = asyncio.create_task(
            mgr.request_approval(sid, "call-2", "bash", {"command": "echo 2"})
        )
        await asyncio.sleep(0)
        pending = mgr.list_pending(sid)
        assert len(pending) == 1
        with pytest.raises(HarnessError) as bad_dec:
            mgr.resolve(sid, pending[0]["id"], "allow_session")  # type: ignore[arg-type]
        assert bad_dec.value.code == "INVALID_DECISION"
        # Resolve it cleanly with allowed-once
        mgr.resolve(sid, pending[0]["id"], "allowed-once")
        dec_once2 = await task_invalid
        assert dec_once2.allowed is True
        assert dec_once2.outcome == "allowed-once"

        # 3. deny returns allowed=False and outcome=rejected
        task_deny = asyncio.create_task(
            mgr.request_approval(sid, "call-3", "custom_exec", {"cmd": "bad"})
        )
        await asyncio.sleep(0)
        pending = mgr.list_pending(sid)
        assert len(pending) == 1
        mgr.resolve(sid, pending[0]["id"], "deny", note="nope")
        dec_deny = await task_deny
        assert dec_deny.allowed is False
        assert dec_deny.decision == "deny"
        assert dec_deny.outcome == "rejected"
        assert dec_deny.note == "nope"
        assert mgr.list_pending(sid) == []

        unsub()
        assert any(e["type"] == "approval/requested" for e in events)
        assert any(e["type"] == "approval/resolved" for e in events)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. AskUserQuestionManager & AskUserQuestionTool
# ---------------------------------------------------------------------------


def test_ask_user_question_tool_answer_and_dismiss() -> None:
    async def _run() -> None:
        mgr = AskUserQuestionManager()
        tool = AskUserQuestionTool(mgr)
        assert tool.name == "ask_user_question"
        assert tool.result_card == "question"
        assert "questions" in tool.parameters["properties"]

        events: list[dict[str, Any]] = []
        unsub = mgr.subscribe(events.append)

        sid = "sess-q"
        args = {
            "questions": [
                {
                    "id": "db",
                    "header": "Database",
                    "question": "Which database should we use?",
                    "options": [
                        {"label": "SQLite", "description": "Zero-config local DB"},
                        {"label": "PostgreSQL", "description": "Production RDBMS"},
                    ],
                    "multiSelect": False,
                }
            ]
        }
        ctx = ToolRunContext(call_id="c-q1", name="ask_user_question", arguments=args, session_id=sid)
        task = asyncio.create_task(tool.execute(args, ctx))
        await asyncio.sleep(0)

        pending = mgr.list_pending(sid)
        assert len(pending) == 1
        qid = pending[0]["id"]
        assert pending[0]["questions"][0]["header"] == "Database"

        mgr.answer(sid, qid, {"db": "SQLite"})
        result = await task
        assert result["status"] == "answered"
        assert result["answers"] == {"db": "SQLite"}

        rendered = tool.render(args, result)
        assert len(rendered) == 1
        assert "SQLite" in rendered[0].text
        meta = tool.presentation_meta(args, result)
        assert meta is not None
        assert meta["answers"] == {"db": "SQLite"}
        assert len(meta["questions"]) == 1

        # Dismiss flow
        ctx2 = ToolRunContext(call_id="c-q2", name="ask_user_question", arguments=args, session_id=sid)
        task2 = asyncio.create_task(tool.execute(args, ctx2))
        await asyncio.sleep(0)
        pending2 = mgr.list_pending(sid)
        assert len(pending2) == 1
        mgr.dismiss(sid, pending2[0]["id"], reason="user cancelled")
        res2 = await task2
        assert res2["status"] == "dismissed"
        rendered2 = tool.render(args, res2)
        assert "dismissed" in rendered2[0].text.lower()

        unsub()
        event_types = [e["type"] for e in events]
        assert "question/asked" in event_types
        assert "question/answered" in event_types
        assert "question/dismissed" in event_types

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. PlanManager & Plan Mode Tools
# ---------------------------------------------------------------------------


def test_plan_manager_and_tools_revise_then_approve(tmp_path: Path) -> None:
    async def _run() -> None:
        mgr = PlanManager(tmp_path)
        enter_tool = EnterPlanModeTool(mgr)
        exit_tool = ExitPlanModeTool(mgr)
        sid = "sess-plan"

        assert enter_tool.name == "enter_plan_mode"
        assert exit_tool.name == "exit_plan_mode"

        # Enter plan mode
        enter_ctx = ToolRunContext(
            call_id="c-enter", name="enter_plan_mode", arguments={"goal": "Add Phase 4"}, session_id=sid
        )
        entered = await enter_tool.execute({"goal": "Add Phase 4"}, enter_ctx)
        assert entered["active"] is True
        assert entered["status"] == "drafting"
        plan_file = tmp_path / "sessions" / sid / "plan.md"
        assert plan_file.is_file()
        assert "Add Phase 4" in plan_file.read_text(encoding="utf-8")

        # Update plan and verify lazy load on a fresh manager
        mgr.update_plan(sid, "# Revised Plan\n\n1. Build modules\n2. Add tests\n")
        fresh = PlanManager(tmp_path)
        assert "Build modules" in fresh.get(sid).content

        # Request exit approval -> revise first
        exit_ctx_1 = ToolRunContext(
            call_id="c-exit-1", name="exit_plan_mode", arguments={"summary": "v1"}, session_id=sid
        )
        exit_task_1 = asyncio.create_task(
            exit_tool.execute({"content": "# Draft v1\n", "summary": "v1"}, exit_ctx_1)
        )
        await asyncio.sleep(0)
        assert mgr.get(sid).status == "awaiting_approval"

        mgr.decide(sid, "revise", feedback="Add edge-case tests")
        res_revise = await exit_task_1
        assert res_revise["decision"] == "revise"
        assert res_revise["approved"] is False
        assert mgr.get(sid).active is True
        assert mgr.get(sid).status == "drafting"
        assert "Add edge-case tests" in exit_tool.render({}, res_revise)[0].text

        # Request exit approval -> approve
        exit_ctx_2 = ToolRunContext(
            call_id="c-exit-2", name="exit_plan_mode", arguments={"summary": "v2"}, session_id=sid
        )
        exit_task_2 = asyncio.create_task(
            exit_tool.execute({"content": "# Final Plan v2\n", "summary": "v2"}, exit_ctx_2)
        )
        await asyncio.sleep(0)
        mgr.decide(sid, "approve", feedback="Looks good")
        res_approve = await exit_task_2
        assert res_approve["decision"] == "approve"
        assert res_approve["approved"] is True
        assert mgr.get(sid).active is False
        assert mgr.get(sid).status == "approved"
        assert "approved" in exit_tool.render({}, res_approve)[0].text.lower()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. SlashCommandRegistry
# ---------------------------------------------------------------------------


def test_slash_command_registry_list_and_execute(tmp_path: Path) -> None:
    async def _run() -> None:
        registry = SlashCommandRegistry()
        cmds = registry.list_commands()
        names = {item["name"] for item in cmds}
        assert {
            "compact",
            "plan",
            "permission",
            "fork",
            "model",
            "export",
            "goal",
            "clear",
        }.issubset(names)
        for item in cmds:
            assert {"name", "description", "usage", "argsHint", "category"}.issubset(item.keys())

        perms = PermissionManager(home=tmp_path)
        plans = PlanManager(tmp_path)
        fake_state = SimpleNamespace(
            home=tmp_path,
            permissions=perms,
            plan_manager=plans,
            settings=SimpleNamespace(provider="deepseek", model="deepseek-flash"),
        )

        # /permission switch & query
        res = await registry.execute_command(fake_state, "s1", "permission", "read-only")
        assert res["ok"] is True
        assert res["command"] == "permission"
        assert res["data"]["preset"] == "read-only"
        assert perms.get_preset("s1") == "read-only"

        bad = await registry.execute_command(fake_state, "s1", "/permission", "invalid-preset")
        assert bad["ok"] is False

        # /plan & /goal
        res_plan = await registry.execute_command(fake_state, "s1", "plan", "Refactor auth")
        assert res_plan["ok"] is True
        assert res_plan["data"]["active"] is True

        res_goal = await registry.execute_command(fake_state, "s1", "goal", "Ship Phase 4")
        assert res_goal["ok"] is True
        assert res_goal["data"]["goal"] == "Ship Phase 4"
        res_goal_get = await registry.execute_command(fake_state, "s1", "goal", "")
        assert res_goal_get["data"]["goal"] == "Ship Phase 4"

        # Unknown command
        unknown = await registry.execute_command(fake_state, "s1", "does_not_exist", "")
        assert unknown["ok"] is False

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. AttachmentStore
# ---------------------------------------------------------------------------


def test_attachment_store_dimensions_dedup_and_size_limit(tmp_path: Path) -> None:
    # Verify stdlib image dimension detectors across formats
    assert detect_image_dimensions(_make_png(120, 80)) == (120, 80)
    assert detect_image_dimensions(_make_gif(32, 16)) == (32, 16)
    assert detect_image_dimensions(_make_jpeg(640, 480)) == (640, 480)
    assert detect_image_dimensions(_make_webp_vp8x(300, 200)) == (300, 200)
    assert detect_image_dimensions(b"plain text file") == (None, None)

    store = AttachmentStore(tmp_path, max_bytes=1024)
    png_bytes = _make_png(64, 48)
    rec1 = store.save(png_bytes, "preview.png", "image/png")
    assert rec1.width == 64
    assert rec1.height == 48
    assert rec1.bytes == len(png_bytes)
    assert rec1.mediaType == "image/png"
    assert rec1.attachmentId.startswith("att_")

    # Deduplication returns the same attachment record
    rec2 = store.save(png_bytes, "duplicate.png", "image/png")
    assert rec2.attachmentId == rec1.attachmentId

    # Read metadata, bytes, and data URL
    meta = store.get_meta(rec1.attachmentId)
    assert meta is not None
    assert meta.width == 64 and meta.height == 48

    read_meta, read_raw = store.read_bytes(rec1.attachmentId)
    assert read_meta.attachmentId == rec1.attachmentId
    assert read_raw == png_bytes

    data_url = store.to_data_url(rec1.attachmentId)
    assert data_url.startswith("data:image/png;base64,")
    assert base64.b64decode(data_url.split(",", 1)[1]) == png_bytes

    # Missing attachment raises HarnessError ATTACHMENT_NOT_FOUND
    with pytest.raises(HarnessError) as exc_missing:
        store.read_bytes("att_" + "0" * 24)
    assert exc_missing.value.code == "ATTACHMENT_NOT_FOUND"

    # Max size limit enforcement
    with pytest.raises(HarnessError) as exc_large:
        store.save(b"x" * 2048, "huge.bin", "application/octet-stream")
    assert exc_large.value.code == "ATTACHMENT_TOO_LARGE"


# ---------------------------------------------------------------------------
# 6. FastAPI routes_phase4 REST integration tests
# ---------------------------------------------------------------------------


def _build_test_app(tmp_path: Path) -> FastAPI:
    app = FastAPI()
    app.state.home = tmp_path
    app.include_router(phase4_router)
    return app


def test_routes_phase4_endpoints(tmp_path: Path) -> None:
    app = _build_test_app(tmp_path)
    client = TestClient(app)
    sid = "sess-http"

    # 1. Permission GET / PUT
    r = client.get(f"/api/sessions/{sid}/permission")
    assert r.status_code == 200
    assert r.json()["preset"] == "workspace-write"

    r = client.put(f"/api/sessions/{sid}/permission", json={"preset": "read-only"})
    assert r.status_code == 200
    assert r.json()["preset"] == "read-only"

    r_bad = client.put(f"/api/sessions/{sid}/permission", json={"preset": "bogus"})
    assert r_bad.status_code == 400
    assert r_bad.json()["error"]["code"] == "INVALID_PERMISSION_PRESET"

    # 2. Approvals GET / POST (including 404 for unknown + resolving a real pending entry)
    r = client.get(f"/api/sessions/{sid}/approvals")
    assert r.status_code == 200
    assert r.json()["approvals"] == []

    r_404 = client.post(
        f"/api/sessions/{sid}/approvals/apr_missing",
        json={"decision": "allow_once"},
    )
    assert r_404.status_code == 404

    # Inject a pending approval request directly onto the lazily created manager
    loop = asyncio.new_event_loop()
    try:
        fut = loop.create_future()
        from dsh.sandbox.permissions import ApprovalRequest

        req = ApprovalRequest(
            id="apr_test123",
            sessionId=sid,
            callId="call-http-1",
            toolName="bash",
            arguments={"command": "echo ok"},
            reason="shell execution",
        )
        app.state.permissions._pending.setdefault(sid, {})[req.id] = (req, fut)

        r_list = client.get(f"/api/sessions/{sid}/approvals")
        assert r_list.status_code == 200
        assert len(r_list.json()["approvals"]) == 1
        assert r_list.json()["approvals"][0]["id"] == "apr_test123"

        r_bad_dec = client.post(
            f"/api/sessions/{sid}/approvals/apr_test123",
            json={"decision": "allow_session", "note": "not allowed"},
        )
        assert r_bad_dec.status_code == 400
        assert r_bad_dec.json()["error"]["code"] == "INVALID_DECISION"

        r_res = client.post(
            f"/api/sessions/{sid}/approvals/apr_test123",
            json={"decision": "allow_once", "note": "approved via HTTP"},
        )
        assert r_res.status_code == 200
        assert r_res.json()["ok"] is True
        assert r_res.json()["decision"]["decision"] == "allow_once"
        assert r_res.json()["decision"]["outcome"] == "allowed-once"
        assert fut.done() and fut.result().allowed is True
    finally:
        loop.close()

    # 3. Questions GET / POST
    r = client.get(f"/api/sessions/{sid}/questions")
    assert r.status_code == 200
    assert r.json()["questions"] == []

    loop2 = asyncio.new_event_loop()
    try:
        q_fut = loop2.create_future()
        from dsh.interaction.ask_user import PendingQuestion

        pq = PendingQuestion(
            id="qst_test123",
            sessionId=sid,
            callId="call-q-http",
            questions=[{"id": "q1", "header": "Mode", "question": "Pick one", "options": [], "multiSelect": False}],
        )
        app.state.ask_user._pending.setdefault(sid, {})[pq.id] = (pq, q_fut)

        r_qlist = client.get(f"/api/sessions/{sid}/questions")
        assert r_qlist.status_code == 200
        assert len(r_qlist.json()["questions"]) == 1

        r_qans = client.post(
            f"/api/sessions/{sid}/questions/qst_test123",
            json={"answers": {"q1": "Fast"}},
        )
        assert r_qans.status_code == 200
        assert r_qans.json()["ok"] is True
        assert r_qans.json()["result"]["answers"] == {"q1": "Fast"}
        assert q_fut.done() and q_fut.result()["status"] == "answered"

        # Alias `/answer` and `dismissed: True` compatibility
        q_fut2 = loop2.create_future()
        pq2 = PendingQuestion(
            id="qst_test456",
            sessionId=sid,
            callId="call-q-http-2",
            questions=[{"id": "q1", "header": "Mode", "question": "Skip me", "options": [], "multiSelect": False}],
        )
        app.state.ask_user._pending.setdefault(sid, {})[pq2.id] = (pq2, q_fut2)
        r_qdis = client.post(
            f"/api/sessions/{sid}/questions/qst_test456/answer",
            json={"answers": {}, "dismissed": True},
        )
        assert r_qdis.status_code == 200
        assert r_qdis.json()["ok"] is True
        assert q_fut2.done() and q_fut2.result()["status"] == "dismissed"
    finally:
        loop2.close()

    # 4. Plan GET / PUT / POST decision
    r = client.get(f"/api/sessions/{sid}/plan")
    assert r.status_code == 200
    assert r.json()["plan"]["active"] is False

    r = client.put(
        f"/api/sessions/{sid}/plan",
        json={"active": True, "goal": "Plan HTTP", "content": "# HTTP Plan\n\nStep 1"},
    )
    assert r.status_code == 200
    assert r.json()["plan"]["active"] is True
    assert "HTTP Plan" in r.json()["plan"]["content"]

    r = client.post(
        f"/api/sessions/{sid}/plan/decision",
        json={"decision": "approve", "feedback": "LGTM"},
    )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["approved"] is True
    assert r.json()["plan"]["status"] == "approved"
    assert r.json()["plan"]["active"] is False

    # 5. Commands GET / POST
    r = client.get("/api/commands")
    assert r.status_code == 200
    cmd_names = {c["name"] for c in r.json()["commands"]}
    assert "permission" in cmd_names and "plan" in cmd_names

    r = client.post(
        f"/api/sessions/{sid}/commands/permission",
        json={"args": "danger-full-access"},
    )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["data"]["preset"] == "danger-full-access"

    # 6. Attachments POST (JSON base64 + raw bytes) & GET
    png = _make_png(24, 18)
    r = client.post(
        "/api/attachments",
        json={
            "filename": "shot.png",
            "mediaType": "image/png",
            "dataBase64": base64.b64encode(png).decode("ascii"),
        },
    )
    assert r.status_code == 200
    att = r.json()["attachment"]
    assert att["width"] == 24
    assert att["height"] == 18
    assert att["mediaType"] == "image/png"
    att_id = att["attachmentId"]

    r_get = client.get(f"/api/attachments/{att_id}")
    assert r_get.status_code == 200
    assert r_get.headers["content-type"].startswith("image/png")
    assert r_get.content == png

    # Raw bytes upload
    r_raw = client.post(
        "/api/attachments",
        content=b"hello attachment",
        headers={"Content-Type": "text/plain", "X-Filename": "note.txt"},
    )
    assert r_raw.status_code == 200
    raw_id = r_raw.json()["attachment"]["attachmentId"]
    r_raw_get = client.get(f"/api/attachments/{raw_id}")
    assert r_raw_get.status_code == 200
    assert r_raw_get.content == b"hello attachment"

    # Missing attachment -> 404
    r_miss = client.get("/api/attachments/att_" + "f" * 24)
    assert r_miss.status_code == 404
