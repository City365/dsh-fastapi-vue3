"""Comprehensive regression & acceptance suite for DSH 0.2.2-rc.5 parity items #22-#27.

Covers:
    22 - Outside-workspace reads pass through (``fs-sandbox`` only fences mutations).
    23 - ``writableRoots`` (workspace + additional + platform temp) and deny-first
         explicit ``sandbox_permissions`` + ``justification`` escalation.
    24 - Atomic staged write: temp dir + fsync + pre-publish abort check + Win32
         DACL copy & ``ReplaceFileW`` overwrite.
    25 - Turn-enclosed ``approval/asked`` & ``approval/decided`` persistence and replay.
    26 - One-shot ``allowed-once`` only (no ``allow_session``) + session-log policy restore.
    27 - Windows ACL ``WRITE_RESTRICTED`` Low-integrity token confinement &
         Kill-on-Close Windows Job process-tree ownership (normal abort & host crash).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import ctypes
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any

import pytest

from dsh.contracts import (
    BlockEndChunk,
    BlockStartChunk,
    FinishChunk,
    GenerateOptions,
    HarnessError,
    LlmModelInfo,
    LlmResolvedModelInfo,
    StreamChunk,
    TextBlock,
    TextDeltaChunk,
    ToolCallBlock,
    ToolRunContext,
    TurnStartData,
    create_user_message,
)
from dsh.contracts.llm import StopFinishReason, ToolCallsFinishReason
from dsh.sandbox import (
    PermissionManager,
    SandboxExecutionPolicy,
    writable_roots,
)
from dsh.server.state import build_state
from dsh.tools.bash import BashTool
from dsh.tools.errors import FsError
from dsh.tools.fsio import AtomicWriteInternals, atomic_write_text
from dsh.workspace import WorkspaceFileService


def _build_test_state(tmp_path: Path, workspace: Path) -> Any:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "settings.json").write_text(
        json.dumps({"provider": "mock", "model": "mock-echo", "cwd": str(workspace)}),
        encoding="utf-8",
    )
    return build_state(home)


# ---------------------------------------------------------------------------
# #22 - Outside-workspace reads pass through
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_22_outside_workspace_reads_pass_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    sibling = tmp_path / "sibling"
    iso_tmp = tmp_path / "isolated-tmp"
    workspace.mkdir()
    sibling.mkdir()
    iso_tmp.mkdir()
    monkeypatch.setattr("dsh.sandbox.roots.tempfile.gettempdir", lambda: str(iso_tmp))

    input_file = sibling / "input.txt"
    input_file.write_text("alpha\nbeta-marker\n", encoding="utf-8")

    state = _build_test_state(tmp_path, workspace)
    sess = state.create_session(cwd=str(workspace))

    for mode in ("workspace-write", "read-only"):
        state.permissions.set_preset(sess.id, mode)

        res_read = await state.pipeline.execute(
            call_id=f"read-{mode}",
            name="read",
            arguments=json.dumps({"path": str(input_file)}),
            session_id=sess.id,
            cwd=str(workspace),
        )
        assert res_read.isError is False, res_read.error
        assert "beta-marker" in res_read.content[0].text

        res_glob = await state.pipeline.execute(
            call_id=f"glob-{mode}",
            name="glob",
            arguments=json.dumps({"pattern": "*.txt", "path": str(sibling)}),
            session_id=sess.id,
            cwd=str(workspace),
        )
        assert res_glob.isError is False, res_glob.error
        assert "input.txt" in res_glob.content[0].text

        res_grep = await state.pipeline.execute(
            call_id=f"grep-{mode}",
            name="grep",
            arguments=json.dumps({"pattern": "beta-marker", "path": str(sibling)}),
            session_id=sess.id,
            cwd=str(workspace),
        )
        assert res_grep.isError is False, res_grep.error
        assert "beta-marker" in res_grep.content[0].text

    # UI file browser service stays strictly confined to workspace.
    svc = WorkspaceFileService()
    with pytest.raises(HarnessError) as exc_info:
        svc.read_file(workspace, "../sibling/input.txt")
    assert exc_info.value.code == "FS_SANDBOX_DENIED"


# ---------------------------------------------------------------------------
# #23 - writableRoots and deny-first explicit escalation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_23a_writable_roots_include_workspace_extra_and_platform_temp(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    extra = tmp_path / "extra-writable"
    sibling_in_temp = tmp_path / "sibling-in-temp"
    workspace.mkdir()
    extra.mkdir()
    sibling_in_temp.mkdir()

    ro_policy = SandboxExecutionPolicy(mode="read-only", workspace_root=str(workspace))
    assert writable_roots(ro_policy) == []

    ws_policy = SandboxExecutionPolicy(
        mode="workspace-write",
        workspace_root=str(workspace),
        additional_writable_roots=(str(extra),),
    )
    roots = writable_roots(ws_policy)
    assert os.path.realpath(str(workspace)) in roots
    assert os.path.realpath(str(extra)) in roots
    assert any(os.path.realpath(str(sibling_in_temp)).lower().startswith(r.lower()) for r in roots)

    # Under default platform tempdir (which contains tmp_path), writing to sibling_in_temp
    # succeeds directly without prompting, matching DSH 0.2.2-rc.5 roots.ts.
    state = _build_test_state(tmp_path, workspace)
    sess = state.create_session(cwd=str(workspace))
    target = sibling_in_temp / "ok.txt"
    res = await state.pipeline.execute(
        call_id="c-temp-write",
        name="write",
        arguments=json.dumps({"path": str(target), "content": "temp-ok\n"}),
        session_id=sess.id,
        cwd=str(workspace),
    )
    assert res.isError is False
    assert target.read_text(encoding="utf-8") == "temp-ok\n"
    assert state.permissions.list_pending(sess.id) == []


@pytest.mark.asyncio
async def test_23b_outside_write_denies_first_then_explicit_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    iso_tmp = tmp_path / "isolated-tmp"
    workspace.mkdir()
    outside.mkdir()
    iso_tmp.mkdir()
    monkeypatch.setattr("dsh.sandbox.roots.tempfile.gettempdir", lambda: str(iso_tmp))

    state = _build_test_state(tmp_path, workspace)
    sess = state.create_session(cwd=str(workspace))
    sess.append("turn/start", TurnStartData(turn=0))

    target = outside / "out.txt"

    # 1. Ordinary write outside writable_roots -> FS_SANDBOX_DENIED + escalation hint (NO approval prompt).
    denied = await state.pipeline.execute(
        call_id="c-deny-1",
        name="write",
        arguments=json.dumps({"path": str(target), "content": "v1\n"}),
        session_id=sess.id,
        cwd=str(workspace),
    )
    assert denied.isError is True
    assert denied.error is not None and denied.error.info is not None
    assert denied.error.info.code == "FS_SANDBOX_DENIED"
    assert "[sandbox: file access denied under workspace-write mode]" in denied.error.message
    assert "[sandbox: escalation available" in denied.error.message
    assert state.permissions.list_pending(sess.id) == []
    assert not target.exists()

    # 2. Unpaired sandbox_permissions without justification -> SANDBOX_ESCALATION_INVALID_ARGUMENT.
    bad_args = await state.pipeline.execute(
        call_id="c-bad-esc",
        name="write",
        arguments=json.dumps(
            {
                "path": str(target),
                "content": "v1\n",
                "sandbox_permissions": "danger-full-access",
            }
        ),
        session_id=sess.id,
        cwd=str(workspace),
    )
    assert bad_args.isError is True
    assert bad_args.error is not None and bad_args.error.info is not None
    assert bad_args.error.info.code == "SANDBOX_ESCALATION_INVALID_ARGUMENT"

    # 3. Explicit escalation rejected -> SANDBOX_ESCALATION_REJECTED, file not created.
    t_rej = asyncio.create_task(
        state.pipeline.execute(
            call_id="c-esc-rej",
            name="write",
            arguments=json.dumps(
                {
                    "path": str(target),
                    "content": "v1\n",
                    "sandbox_permissions": "danger-full-access",
                    "justification": "Write external output file",
                }
            ),
            session_id=sess.id,
            cwd=str(workspace),
        )
    )
    await asyncio.sleep(0.02)
    pending = state.permissions.list_pending(sess.id)
    assert len(pending) == 1
    state.permissions.resolve(sess.id, pending[0]["id"], "deny")
    res_rej = await t_rej
    assert res_rej.isError is True
    assert res_rej.error is not None and res_rej.error.info is not None
    assert res_rej.error.info.code == "SANDBOX_ESCALATION_REJECTED"
    assert not target.exists()

    # 4. Explicit escalation allowed-once -> succeeds and writes file.
    t_ok = asyncio.create_task(
        state.pipeline.execute(
            call_id="c-esc-ok",
            name="write",
            arguments=json.dumps(
                {
                    "path": str(target),
                    "content": "v1\n",
                    "sandbox_permissions": "danger-full-access",
                    "justification": "Write external output file",
                }
            ),
            session_id=sess.id,
            cwd=str(workspace),
        )
    )
    await asyncio.sleep(0.02)
    pending = state.permissions.list_pending(sess.id)
    assert len(pending) == 1
    state.permissions.resolve(sess.id, pending[0]["id"], "allow_once")
    res_ok = await t_ok
    assert res_ok.isError is False
    assert target.read_text(encoding="utf-8") == "v1\n"


# ---------------------------------------------------------------------------
# #24 - Atomic staged write, fsync, pre-publish abort check, Win32 replace
# ---------------------------------------------------------------------------


def test_24_atomic_staged_write_abort_fault_and_win32_replace(tmp_path: Path) -> None:
    target = tmp_path / "data.txt"
    target.write_text("ORIGINAL-CONTENT\n", encoding="utf-8")

    # 1. Pre-publish abort after temp write+fsync preserves old file and cleans staging dir.
    signal = asyncio.Event()
    fsync_called = False
    observed_staging: list[Path] = []

    def _fsync(fd: int) -> None:
        nonlocal fsync_called
        fsync_called = True
        os.fsync(fd)

    def _inspect_and_abort(staging_dir: Path, temp_path: Path) -> None:
        observed_staging.append(staging_dir)
        assert temp_path.is_file()
        assert temp_path.read_text(encoding="utf-8") == "NEW-UNPUBLISHED\n"
        signal.set()

    with pytest.raises(FsError) as abort_exc:
        atomic_write_text(
            target,
            "NEW-UNPUBLISHED\n",
            signal=signal,
            existing_destination=True,
            internals=AtomicWriteInternals(fsync=_fsync, inspect_temp=_inspect_and_abort),
        )
    assert abort_exc.value.code == "FS_ABORTED"
    assert fsync_called is True
    assert target.read_text(encoding="utf-8") == "ORIGINAL-CONTENT\n"
    assert observed_staging and not observed_staging[0].exists()

    # 2. Mid-write I/O fault preserves original file and removes staging residue.
    def _failing_write(_fd: int, _chunk: bytes) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    with pytest.raises(FsError) as io_exc:
        atomic_write_text(
            target,
            "SHOULD-FAIL\n",
            existing_destination=True,
            internals=AtomicWriteInternals(write_chunk=_failing_write),
        )
    assert io_exc.value.code == "FS_IO_ERROR"
    assert target.read_text(encoding="utf-8") == "ORIGINAL-CONTENT\n"
    assert not list(tmp_path.glob("*.tmpdir"))

    # 3. Live overwrite (on Windows exercises real GetFileSecurityW/SetFileSecurityW/ReplaceFileW).
    atomic_write_text(target, "COMMITTED-V2\n", existing_destination=True)
    assert target.read_text(encoding="utf-8") == "COMMITTED-V2\n"
    assert not list(tmp_path.glob("*.tmpdir"))


# ---------------------------------------------------------------------------
# #25 - Turn-enclosed approval/asked + approval/decided persistence & replay
# ---------------------------------------------------------------------------


class _ScriptedEscalatingAdapter:
    """Adapter that issues one escalating write call on step 1, then replies DONE on step 2."""

    provider = "scripted-approval"
    name = "Scripted Approval"

    def __init__(self, target_path: Path) -> None:
        self._target_path = target_path

    def provider_info(self, provider: str) -> dict[str, Any]:
        return {"id": provider, "name": self.name}

    def list_models(self) -> list[LlmModelInfo]:
        return [LlmModelInfo(provider=self.provider, id="esc-model", name="Esc Model")]

    def resolve_model(self, provider: str, model: str) -> LlmResolvedModelInfo:
        return LlmResolvedModelInfo(provider=provider, id=model, name=model)

    async def stream(self, options: GenerateOptions) -> AsyncIterator[StreamChunk]:
        has_tool_result = any(
            (m.get("role") if isinstance(m, dict) else getattr(m, "role", None)) == "tool"
            for m in (options.messages or [])
        )
        if not has_tool_result:
            call = ToolCallBlock(
                id="call-esc-1",
                name="write",
                arguments=json.dumps(
                    {
                        "path": str(self._target_path),
                        "content": "escalated\n",
                        "sandbox_permissions": "danger-full-access",
                        "justification": "Write file outside workspace",
                    }
                ),
            )
            yield BlockStartChunk(index=0, blockType="tool-call")
            yield BlockEndChunk(index=0, block=call)
            yield FinishChunk(reason=ToolCallsFinishReason())
        else:
            yield BlockStartChunk(index=0, blockType="text")
            yield TextDeltaChunk(index=0, text="DONE")
            yield BlockEndChunk(index=0, block=TextBlock(text="DONE"))
            yield FinishChunk(reason=StopFinishReason())


@pytest.mark.asyncio
async def test_25_approval_audit_events_persist_and_replay_across_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    iso_tmp = tmp_path / "isolated-tmp"
    workspace.mkdir()
    outside.mkdir()
    iso_tmp.mkdir()
    monkeypatch.setattr("dsh.sandbox.roots.tempfile.gettempdir", lambda: str(iso_tmp))

    state = _build_test_state(tmp_path, workspace)
    target = outside / "audit.txt"
    state.llm.register(_ScriptedEscalatingAdapter(target))

    # Outside an open turn, PermissionManager rejects bare approval requests (matches user-approval/index.ts).
    idle_sess = state.create_session(cwd=str(workspace), provider="scripted-approval", model="esc-model")
    with pytest.raises(HarnessError) as outside_exc:
        await state.permissions.request_approval(idle_sess.id, "call-idle", "write", {}, reason="idle")
    assert outside_exc.value.code == "APPROVAL_OUTSIDE_TURN"

    # Run 3 full Agent turns covering allowed-once, rejected, and cancelled-on-abort.
    for scenario in ("allowed-once", "rejected", "cancelled"):
        if target.exists():
            target.unlink()
        sess = state.create_session(cwd=str(workspace), provider="scripted-approval", model="esc-model")
        state.enqueue(sess.id, create_user_message([TextBlock(text=f"Run {scenario}")]))

        # Wait for pending approval
        deadline = time.monotonic() + 5.0
        while not state.permissions.list_pending(sess.id):
            assert time.monotonic() < deadline, f"approval never arrived for {scenario}"
            await asyncio.sleep(0.01)

        pending = state.permissions.list_pending(sess.id)
        assert len(pending) == 1
        req_id = pending[0]["id"]
        if scenario == "allowed-once":
            state.permissions.resolve(sess.id, req_id, "allow_once")
        elif scenario == "rejected":
            state.permissions.resolve(sess.id, req_id, "deny", note="not now")
        else:
            state.interrupt(sess.id)

        await state.wait_idle(sess.id, timeout=5.0)
        assert state.permissions.list_pending(sess.id) == []

        # Reload session directly from JSONL on disk to verify durable replay!
        reloaded = state.store.get(sess.id)
        asked = [ev for ev in reloaded.events if ev.type == "approval/asked"]
        decided = [ev for ev in reloaded.events if ev.type == "approval/decided"]
        assert len(asked) == 1, f"{scenario}: expected 1 approval/asked"
        assert len(decided) == 1, f"{scenario}: expected 1 approval/decided"
        assert asked[0].data.id == decided[0].data.id == req_id
        assert asked[0].data.toolName == "write"
        assert asked[0].data.callId == "call-esc-1"
        assert "danger-full-access" in (asked[0].data.reason or "")
        assert decided[0].data.outcome == scenario

        if scenario == "allowed-once":
            assert target.read_text(encoding="utf-8") == "escalated\n"
        elif scenario == "cancelled":
            turn_end = reloaded.last_event_of("turn/end")
            assert turn_end is not None and turn_end.data.reason.kind == "aborted"
            assert not target.exists()
        else:
            assert not target.exists()

    await state.close_async()


# ---------------------------------------------------------------------------
# #26 - One-shot approval only + session-log policy restore
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_26_one_shot_only_and_session_log_policy_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    iso_tmp = tmp_path / "isolated-tmp"
    workspace.mkdir()
    outside.mkdir()
    iso_tmp.mkdir()
    monkeypatch.setattr("dsh.sandbox.roots.tempfile.gettempdir", lambda: str(iso_tmp))

    state = _build_test_state(tmp_path, workspace)
    sess = state.create_session(cwd=str(workspace))
    sess.append("turn/start", TurnStartData(turn=0))

    # 1. allow_once only covers ONE call; second escalating call to the same tool prompts again.
    f1 = outside / "one.txt"
    f2 = outside / "two.txt"
    for call_id, target in (("c-1", f1), ("c-2", f2)):
        task = asyncio.create_task(
            state.pipeline.execute(
                call_id=call_id,
                name="write",
                arguments=json.dumps(
                    {
                        "path": str(target),
                        "content": "once\n",
                        "sandbox_permissions": "danger-full-access",
                        "justification": f"Write {target.name}",
                    }
                ),
                session_id=sess.id,
                cwd=str(workspace),
            )
        )
        await asyncio.sleep(0.02)
        pending = state.permissions.list_pending(sess.id)
        assert len(pending) == 1
        with pytest.raises(HarnessError) as bad_exc:
            state.permissions.resolve(sess.id, pending[0]["id"], "allow_session")  # type: ignore[arg-type]
        assert bad_exc.value.code == "INVALID_DECISION"
        state.permissions.resolve(sess.id, pending[0]["id"], "allow_once")
        res = await task
        assert res.isError is False

    # 2. Policy switches persist in session log and restore without permissions.json!
    state.permissions.set_preset(sess.id, "read-only")
    state.permissions.set_approval_policy(sess.id, "never")
    reloaded_sess = state.store.get(sess.id)

    fresh_mgr = PermissionManager(home=None, session_resolver=lambda _sid: reloaded_sess)
    assert fresh_mgr.get_preset(sess.id) == "read-only"
    assert fresh_mgr.get_approval_policy(sess.id) == "never"


# ---------------------------------------------------------------------------
# #27 - Windows ACL restricted token & Kill-on-Close Job ownership
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific ACL sandbox and Job tests")
@pytest.mark.asyncio
async def test_27a_windows_acl_restricted_token_and_escalation(tmp_path: Path) -> None:
    import tempfile as _tf

    # Use normal user-owned directories (pytest's tmp_path applies an OWNER RIGHTS-only DACL).
    base_dir = Path(_tf.mkdtemp(prefix="dsh-acl-test-"))
    workspace = base_dir / "workspace"
    outside = base_dir / "outside-acl"
    workspace.mkdir()
    outside.mkdir()
    try:
        state = _build_test_state(tmp_path, workspace)
        # Use cmd so test executes deterministically without PowerShell startup overhead.
        state.registry._tools["bash"] = BashTool(shell="cmd")
        sess = state.create_session(cwd=str(workspace))
        sess.append("turn/start", TurnStartData(turn=0))

        # 1. read-only: kernel denies write inside workspace + tool reports sandbox denial markers.
        state.permissions.set_preset(sess.id, "read-only")
        ro_res = await state.pipeline.execute(
            call_id="c-win-ro",
            name="bash",
            arguments=json.dumps({"command": "echo nope > ro_denied.txt", "description": "Try write in read-only"}),
            session_id=sess.id,
            cwd=str(workspace),
        )
        assert ro_res.isError is False  # shell non-zero exits are rendered into tool text
        ro_text = ro_res.content[0].text
        assert "[sandbox: file access denied under read-only mode]" in ro_text
        assert "[sandbox: escalation available" in ro_text
        assert not (workspace / "ro_denied.txt").exists()

        # 2. workspace-write: inside workspace succeeds; outside workspace (non-private-temp) denied by kernel.
        state.permissions.set_preset(sess.id, "workspace-write")
        ws_in = await state.pipeline.execute(
            call_id="c-win-ws-in",
            name="bash",
            arguments=json.dumps({"command": "echo ok > ws_ok.txt", "description": "Write inside workspace"}),
            session_id=sess.id,
            cwd=str(workspace),
        )
        assert ws_in.isError is False
        assert (workspace / "ws_ok.txt").exists(), f"ws_in={ws_in}"

        out_target = outside / "acl_blocked.txt"
        ws_out = await state.pipeline.execute(
            call_id="c-win-ws-out",
            name="bash",
            arguments=json.dumps({"command": f"echo no > {out_target}", "description": "Write outside workspace"}),
            session_id=sess.id,
            cwd=str(workspace),
        )
        assert ws_out.isError is False
        assert "[sandbox: file access denied under workspace-write mode]" in ws_out.content[0].text
        assert not out_target.exists()

        # 3. Escalate that exact command with sandbox_permissions=danger-full-access + allow_once -> succeeds.
        esc_task = asyncio.create_task(
            state.pipeline.execute(
                call_id="c-win-ws-esc",
                name="bash",
                arguments=json.dumps(
                    {
                        "command": f"echo ok > {out_target}",
                        "description": "Write outside workspace with escalation",
                        "sandbox_permissions": "danger-full-access",
                        "justification": "Write external test file",
                    }
                ),
                session_id=sess.id,
                cwd=str(workspace),
            )
        )
        await asyncio.sleep(0.05)
        pending = state.permissions.list_pending(sess.id)
        assert len(pending) == 1
        state.permissions.resolve(sess.id, pending[0]["id"], "allow_once")
        esc_res = await esc_task
        assert esc_res.isError is False
        assert out_target.exists()
    finally:
        shutil.rmtree(base_dir, ignore_errors=True)


def _win32_pid_alive(pid: int) -> bool:
    SYNCHRONIZE = 0x00100000
    WAIT_TIMEOUT = 258
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.WaitForSingleObject.restype = ctypes.c_uint32
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k32.OpenProcess(SYNCHRONIZE, False, pid)
    if not h:
        return False
    try:
        return k32.WaitForSingleObject(ctypes.c_void_p(h), 0) == WAIT_TIMEOUT
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific Kill-on-Close Job test")
@pytest.mark.asyncio
async def test_27b_windows_kill_on_close_job_abort_and_host_crash(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    # Part 1: Normal abort kills child + grandchild via TerminateJobObject and returns ABORTED.
    state = _build_test_state(tmp_path, workspace)
    state.registry._tools["bash"] = BashTool(shell="cmd")
    sess = state.create_session(cwd=str(workspace))
    state.permissions.set_preset(sess.id, "danger-full-access")

    pid_file = workspace / "grandchild.pid"
    sleeper_script = workspace / "sleeper.py"
    sleeper_script.write_text(
        f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n",
        encoding="utf-8",
    )
    py_exe = sys.executable
    cmd_str = f"{py_exe} {sleeper_script}"
    signal = asyncio.Event()
    task = asyncio.create_task(
        state.pipeline.execute(
            call_id="c-win-abort",
            name="bash",
            arguments=json.dumps({"command": cmd_str, "description": "Long sleep for abort"}),
            session_id=sess.id,
            signal=signal,
            cwd=str(workspace),
        )
    )
    deadline = time.monotonic() + 5.0
    while not pid_file.exists() or not pid_file.read_text(encoding="utf-8").strip():
        assert time.monotonic() < deadline, "grandchild never wrote pid"
        await asyncio.sleep(0.02)
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert _win32_pid_alive(grandchild_pid) is True

    signal.set()
    res = await asyncio.wait_for(task, timeout=5.0)
    assert res.isError is True
    assert res.error is not None and res.error.info is not None
    assert res.error.info.code == "ABORTED"
    await asyncio.sleep(0.1)
    assert _win32_pid_alive(grandchild_pid) is False

    # Part 2: Host force-kill (TerminateProcess) automatically terminates child via Kill-on-Close Job!
    host_script = tmp_path / "host_job_holder.py"
    crash_child_script = tmp_path / "crash_child.py"
    child_pid_file = tmp_path / "crash_child.pid"
    crash_child_script.write_text(
        f"import os, time\nopen({str(child_pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n",
        encoding="utf-8",
    )
    backend_root = str(Path(__file__).resolve().parents[1])
    host_script.write_text(
        "\n".join(
            [
                "import sys, time",
                f"sys.path.insert(0, {backend_root!r})",
                "from dsh.sandbox.win32_process import spawn_piped_job_process",
                f"proc = spawn_piped_job_process({py_exe!r}, [{str(crash_child_script)!r}], {str(workspace)!r})",
                "time.sleep(60)",
            ]
        ),
        encoding="utf-8",
    )
    host_proc = subprocess.Popen([py_exe, str(host_script)])
    try:
        deadline = time.monotonic() + 5.0
        while not child_pid_file.exists() or not child_pid_file.read_text(encoding="utf-8").strip():
            assert time.monotonic() < deadline, "crash-test child never started"
            await asyncio.sleep(0.02)
        orphan_candidate_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert _win32_pid_alive(orphan_candidate_pid) is True

        # Abruptly TerminateProcess the intermediate host (simulates crash / kill -9).
        host_proc.kill()
        host_proc.wait(timeout=5)

        # Windows kernel closes the Job handle on host exit -> child MUST die automatically!
        dead_deadline = time.monotonic() + 3.0
        while _win32_pid_alive(orphan_candidate_pid) and time.monotonic() < dead_deadline:
            await asyncio.sleep(0.05)
        assert _win32_pid_alive(orphan_candidate_pid) is False
    finally:
        if host_proc.poll() is None:
            host_proc.kill()
            host_proc.wait(timeout=5)
