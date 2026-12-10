"""End-to-end tests proving DSH 0.2.2-rc.5 sandbox policies, escalation, and plan mode."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from dsh.contracts import TurnStartData
from dsh.server.state import build_state


@pytest.mark.asyncio
async def test_workspace_write_denies_outside_first_then_escalates_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    iso_tmp = tmp_path / "isolated-tmp"
    workspace.mkdir()
    outside.mkdir()
    iso_tmp.mkdir()
    monkeypatch.setattr("dsh.sandbox.roots.tempfile.gettempdir", lambda: str(iso_tmp))

    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(
        json.dumps({"provider": "mock", "model": "mock-echo", "cwd": str(workspace)}),
        encoding="utf-8",
    )
    state = build_state(home)
    sess = state.create_session(cwd=str(workspace))
    sid = sess.id
    sess.append("turn/start", TurnStartData(turn=0))

    assert state.permissions.get_preset(sid) == "workspace-write"

    # 1. Writing inside workspace succeeds without approval.
    in_file = workspace / "ok.txt"
    res_in = await state.pipeline.execute(
        call_id="c-in",
        name="write",
        arguments=json.dumps({"path": str(in_file), "content": "inside\n"}),
        session_id=sid,
        cwd=str(workspace),
    )
    assert res_in.isError is False
    assert in_file.read_text(encoding="utf-8") == "inside\n"

    # 2. Ordinary write outside writable_roots fails with FS_SANDBOX_DENIED + escalation hint (no prompt yet).
    out_file = outside / "escape.txt"
    res_denied = await state.pipeline.execute(
        call_id="c-out-denied",
        name="write",
        arguments=json.dumps({"path": str(out_file), "content": "nope\n"}),
        session_id=sid,
        cwd=str(workspace),
    )
    assert res_denied.isError is True
    assert res_denied.error is not None and res_denied.error.info is not None
    assert res_denied.error.info.code == "FS_SANDBOX_DENIED"
    assert "[sandbox: file access denied under workspace-write mode]" in res_denied.error.message
    assert "sandbox_permissions" in res_denied.error.message
    assert state.permissions.list_pending(sid) == []
    assert not out_file.exists()

    # 3. Retrying with explicit sandbox_permissions + justification prompts for approval; denying blocks it.
    task_reject = asyncio.create_task(
        state.pipeline.execute(
            call_id="c-out-reject",
            name="write",
            arguments=json.dumps(
                {
                    "path": str(out_file),
                    "content": "nope\n",
                    "sandbox_permissions": "danger-full-access",
                    "justification": "Write artifact outside workspace",
                }
            ),
            session_id=sid,
            cwd=str(workspace),
        )
    )
    await asyncio.sleep(0.02)
    pending = state.permissions.list_pending(sid)
    assert len(pending) == 1
    assert pending[0]["toolName"] == "write"
    state.permissions.resolve(sid, pending[0]["id"], "deny", note="keep inside repo")

    res_reject = await task_reject
    assert res_reject.isError is True
    assert res_reject.error is not None and res_reject.error.info is not None
    assert res_reject.error.info.code == "SANDBOX_ESCALATION_REJECTED"
    assert "keep inside repo" in res_reject.error.message
    assert not out_file.exists()

    # 4. Approving allow_once succeeds for THIS call only (no session-wide tool allowlist).
    task_allow = asyncio.create_task(
        state.pipeline.execute(
            call_id="c-out-allow",
            name="write",
            arguments=json.dumps(
                {
                    "path": str(out_file),
                    "content": "approved\n",
                    "sandbox_permissions": "danger-full-access",
                    "justification": "Write approved artifact",
                }
            ),
            session_id=sid,
            cwd=str(workspace),
        )
    )
    await asyncio.sleep(0.02)
    pending = state.permissions.list_pending(sid)
    assert len(pending) == 1
    state.permissions.resolve(sid, pending[0]["id"], "allow_once")
    res_allow = await task_allow
    assert res_allow.isError is False
    assert out_file.read_text(encoding="utf-8") == "approved\n"

    # Approval audit trail persisted in session log (2 asked + 2 decided pairs).
    asked = [e for e in sess.events if e.type == "approval/asked"]
    decided = [e for e in sess.events if e.type == "approval/decided"]
    assert len(asked) == 2 and len(decided) == 2
    assert [e.data.outcome for e in decided] == ["rejected", "allowed-once"]
    assert [e.data.id for e in asked] == [e.data.id for e in decided]


@pytest.mark.asyncio
async def test_read_only_danger_full_access_and_plan_mode_enforcement(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(
        json.dumps({"provider": "mock", "model": "mock-echo", "cwd": str(workspace)}),
        encoding="utf-8",
    )
    state = build_state(home)
    sess = state.create_session(cwd=str(workspace))
    sid = sess.id
    sess.append("turn/start", TurnStartData(turn=0))

    sample = workspace / "sample.txt"
    sample.write_text("hello\n", encoding="utf-8")

    # read-only: read allowed; ordinary write denied immediately with FS_SANDBOX_DENIED.
    state.permissions.set_preset(sid, "read-only")
    res_read = await state.pipeline.execute(
        call_id="c-read",
        name="read",
        arguments=json.dumps({"path": str(sample)}),
        session_id=sid,
        cwd=str(workspace),
    )
    assert res_read.isError is False

    res_write = await state.pipeline.execute(
        call_id="c-ro-write",
        name="write",
        arguments=json.dumps({"path": str(workspace / "blocked.txt"), "content": "x"}),
        session_id=sid,
        cwd=str(workspace),
    )
    assert res_write.isError is True
    assert res_write.error is not None and res_write.error.info is not None
    assert res_write.error.info.code == "FS_SANDBOX_DENIED"
    assert "[sandbox: file access denied under read-only mode]" in res_write.error.message

    # danger-full-access: bash and write proceed directly without approval.
    state.permissions.set_preset(sid, "danger-full-access")
    res_full_write = await state.pipeline.execute(
        call_id="c-full-write",
        name="write",
        arguments=json.dumps({"path": str(workspace / "allowed.txt"), "content": "ok\n"}),
        session_id=sid,
        cwd=str(workspace),
    )
    assert res_full_write.isError is False

    # Plan mode: even under danger-full-access, non-plan writes and bash are deterministically denied.
    plan_state = state.plan_manager.enter(sid, goal="Draft architecture")
    plan_path = Path(plan_state.planPath)

    res_plan_bash = await state.pipeline.execute(
        call_id="c-plan-bash",
        name="bash",
        arguments=json.dumps({"command": "echo nope", "description": "blocked by plan mode"}),
        session_id=sid,
        cwd=str(workspace),
    )
    assert res_plan_bash.isError is True
    assert "plan mode" in res_plan_bash.error.message.lower()  # type: ignore[union-attr]

    res_plan_src = await state.pipeline.execute(
        call_id="c-plan-src",
        name="write",
        arguments=json.dumps({"path": str(workspace / "app.py"), "content": "print(1)\n"}),
        session_id=sid,
        cwd=str(workspace),
    )
    assert res_plan_src.isError is True
    assert "plan mode" in res_plan_src.error.message.lower()  # type: ignore[union-attr]

    # Writing to the session's own plan.md is allowed in plan mode.
    res_plan_md = await state.pipeline.execute(
        call_id="c-plan-md",
        name="write",
        arguments=json.dumps({"path": str(plan_path), "content": "# Plan\n1. Do X\n"}),
        session_id=sid,
        cwd=str(workspace),
    )
    assert res_plan_md.isError is False
    assert "Do X" in plan_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_subagent_approval_policy_never_and_abort_cancels(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(
        json.dumps({"provider": "mock", "model": "mock-echo", "cwd": str(workspace)}),
        encoding="utf-8",
    )
    state = build_state(home)
    parent = state.create_session(cwd=str(workspace))
    parent.append("turn/start", TurnStartData(turn=0))
    child = state.store.create(
        cwd=str(workspace),
        model="mock-echo",
        title="Child",
        header_meta={"parentSession": parent.id, "origin": "subagent", "delegationDepth": 1},
    )
    state._sessions[child.id] = child
    state.permissions.set_preset(child.id, "workspace-write", session=child, source="delegation")
    state.permissions.set_approval_policy(child.id, "never", session=child, source="delegation")
    child.append("turn/start", TurnStartData(turn=0))

    # Child requesting escalation under approvalPolicy='never' rejects immediately without hanging.
    res_child = await asyncio.wait_for(
        state.pipeline.execute(
            call_id="c-child-escalate",
            name="write",
            arguments=json.dumps(
                {
                    "path": str(workspace / "child.txt"),
                    "content": "hi",
                    "sandbox_permissions": "danger-full-access",
                    "justification": "escalate from child",
                }
            ),
            session_id=child.id,
            cwd=str(workspace),
        ),
        timeout=2.0,
    )
    assert res_child.isError is True
    assert res_child.error is not None and res_child.error.info is not None
    assert res_child.error.info.code == "SANDBOX_ESCALATION_REJECTED"
    assert state.permissions.list_pending(child.id) == []
    child_decided = [e for e in child.events if e.type == "approval/decided"]
    assert len(child_decided) == 1 and child_decided[0].data.outcome == "rejected"

    # Aborting while a parent escalation approval is pending settles cleanly and logs cancelled.
    signal = asyncio.Event()
    task_abort = asyncio.create_task(
        state.pipeline.execute(
            call_id="c-abort-esc",
            name="write",
            arguments=json.dumps(
                {
                    "path": str(workspace / "abort.txt"),
                    "content": "wait",
                    "sandbox_permissions": "danger-full-access",
                    "justification": "waiting for approval",
                }
            ),
            session_id=parent.id,
            signal=signal,
            cwd=str(workspace),
        )
    )
    await asyncio.sleep(0.02)
    assert len(state.permissions.list_pending(parent.id)) == 1
    signal.set()
    res_aborted = await asyncio.wait_for(task_abort, timeout=2.0)
    assert res_aborted.isError is True
    assert state.permissions.list_pending(parent.id) == []
    parent_decided = [e for e in parent.events if e.type == "approval/decided"]
    assert len(parent_decided) == 1 and parent_decided[0].data.outcome == "cancelled"
