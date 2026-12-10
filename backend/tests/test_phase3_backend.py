"""Phase 3 backend tests: workspaces, directory picker, open-in-app, files, and terminals."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dsh.contracts import HarnessError  # noqa: E402
from dsh.server.routes_sessions import router as sessions_router  # noqa: E402
from dsh.server.routes_terminal import router as terminal_router  # noqa: E402
from dsh.server.routes_workspace import router as workspace_router  # noqa: E402
from dsh.server.state import build_state  # noqa: E402
from dsh.terminal import TerminalManager  # noqa: E402
from dsh.workspace import (  # noqa: E402
    WorkspaceFileService,
    WorkspaceStore,
    browse_directory,
    detect_open_in_apps,
    open_path_in_app,
)

# Minimal valid 1x1 transparent PNG.
TINY_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def _echo_command(shell_path: str, token: str) -> str:
    base = Path(shell_path).name.lower()
    if "powershell" in base or "pwsh" in base:
        return f"Write-Output {token}\r"
    return f"echo {token}\r"


# ---------------------------------------------------------------------------
# 1. WorkspaceStore CRUD + dedup + atomic persistence
# ---------------------------------------------------------------------------


def test_workspace_store_crud_dedup_and_persistence(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws_a = tmp_path / "project-a"
    ws_b = tmp_path / "project-b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "sub").mkdir()
    plain_file = tmp_path / "not-a-dir.txt"
    plain_file.write_text("hello", encoding="utf-8")

    store = WorkspaceStore(home)
    assert store.list() == []

    # Invalid paths rejected loudly.
    with pytest.raises(HarnessError) as missing_exc:
        store.create(str(tmp_path / "does-not-exist"))
    assert missing_exc.value.code == "FS_NOT_FOUND"

    with pytest.raises(HarnessError) as file_exc:
        store.create(str(plain_file))
    assert file_exc.value.code == "FS_NOT_DIRECTORY"

    # Create and deduplicate via non-canonical path.
    created_a = store.create(str(ws_a))
    assert created_a.name == "project-a"
    assert created_a.archived is False
    assert created_a.pinned is False
    assert (home / "storages" / "workspaces.json").is_file()

    dup_a = store.create(str(ws_a / "sub" / ".."))
    assert dup_a.id == created_a.id
    assert len(store.list()) == 1

    created_b = store.create(str(ws_b), name="Beta")
    assert created_b.name == "Beta"
    assert len(store.list()) == 2

    # Update + pinning order + archive filtering.
    updated_a = store.update(created_a.id, name="Alpha", pinned=True)
    assert updated_a.name == "Alpha"
    assert updated_a.pinned is True

    store.update(created_b.id, archived=True)
    all_items = store.list()
    assert [item.id for item in all_items] == [created_a.id, created_b.id]
    active_items = store.list(include_archived=False)
    assert [item.id for item in active_items] == [created_a.id]

    with pytest.raises(HarnessError) as blank_exc:
        store.update(created_a.id, name="   ")
    assert blank_exc.value.code == "INVALID_REQUEST"

    # Touch updates lastOpenedAt.
    before_touch = store.get(created_a.id).lastOpenedAt
    time.sleep(0.01)
    touched = store.touch(created_a.id)
    assert touched.lastOpenedAt >= before_touch

    # Reload from persisted JSON.
    reloaded = WorkspaceStore(home)
    assert reloaded.get(created_a.id).name == "Alpha"
    assert reloaded.get(created_a.id).pinned is True
    assert reloaded.get(created_b.id).archived is True

    # Delete removes and raises WORKSPACE_NOT_FOUND on subsequent lookup.
    reloaded.delete(created_b.id)
    assert [item.id for item in reloaded.list()] == [created_a.id]
    with pytest.raises(HarnessError) as gone_exc:
        reloaded.get(created_b.id)
    assert gone_exc.value.code == "WORKSPACE_NOT_FOUND"


# ---------------------------------------------------------------------------
# 2. Directory picker browsing
# ---------------------------------------------------------------------------


def test_browse_directory_lists_subdirs_and_git_flag(tmp_path: Path) -> None:
    (tmp_path / "zebra").mkdir()
    git_repo = tmp_path / "alpha-repo"
    git_repo.mkdir()
    (git_repo / ".git").mkdir()
    (tmp_path / "plain.txt").write_text("ignore me", encoding="utf-8")

    listing = browse_directory(str(tmp_path))
    assert listing["current"] == str(tmp_path.resolve())
    assert listing["parent"] == str(tmp_path.resolve().parent)
    names = [entry["name"] for entry in listing["entries"]]
    assert names == ["alpha-repo", "zebra"]
    assert listing["entries"][0]["isDir"] is True
    assert listing["entries"][0]["hasGit"] is True
    assert listing["entries"][1]["hasGit"] is False

    # Empty path lists Windows drive roots on Windows, or home directory on POSIX.
    root_listing = browse_directory("")
    assert isinstance(root_listing["entries"], list)
    if os.name == "nt":
        assert root_listing["current"] == ""
        assert root_listing["parent"] is None
        assert any(entry["name"].endswith(":\\") for entry in root_listing["entries"])

    with pytest.raises(HarnessError) as err:
        browse_directory(str(tmp_path / "plain.txt"))
    assert err.value.code == "FS_NOT_DIRECTORY"


# ---------------------------------------------------------------------------
# 3. Open-in-App probing and safe launch
# ---------------------------------------------------------------------------


def test_open_in_app_detection_and_safe_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps = detect_open_in_apps()
    assert isinstance(apps, list)
    assert len(apps) >= 1
    app_ids = [app["id"] for app in apps]
    if sys.platform == "win32":
        assert "explorer" in app_ids
        assert "terminal" in app_ids

    popen_mock = MagicMock()
    monkeypatch.setattr("dsh.workspace.store.subprocess.Popen", popen_mock)

    chosen_id = apps[0]["id"]
    result = open_path_in_app(str(tmp_path), chosen_id)
    assert result["ok"] is True
    assert result["appId"] == chosen_id
    assert result["path"] == str(tmp_path.resolve())
    popen_mock.assert_called_once()
    call_args, call_kwargs = popen_mock.call_args
    assert isinstance(call_args[0], list)
    assert call_kwargs.get("shell", False) is False

    with pytest.raises(HarnessError) as bad_app:
        open_path_in_app(str(tmp_path), "nonexistent-editor-xyz")
    assert bad_app.value.code == "APP_NOT_FOUND"

    with pytest.raises(HarnessError) as bad_path:
        open_path_in_app(str(tmp_path / "nope"), chosen_id)
    assert bad_path.value.code == "FS_NOT_FOUND"


# ---------------------------------------------------------------------------
# 4. WorkspaceFileService: tree, read, traversal denial, images, change feed
# ---------------------------------------------------------------------------


def test_workspace_file_service_tree_read_sandbox_and_changes(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    outside = tmp_path / "secret.txt"
    root.mkdir()
    outside.write_text("TOP SECRET", encoding="utf-8")

    # Skipped heavy dirs.
    for skipped in (".git", "node_modules", "__pycache__", ".venv", "dist", ".pytest_cache"):
        d = root / skipped
        d.mkdir()
        (d / "ignored.txt").write_text("ignored", encoding="utf-8")

    # Real workspace layout.
    src_dir = root / "src"
    src_dir.mkdir()
    (src_dir / "main.py").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
    (root / "README.md").write_text("# Hello\nWorld\n", encoding="utf-8")
    (root / "pixel.png").write_bytes(TINY_PNG_BYTES)
    (root / "raw.bin").write_bytes(b"\x00\x01\x02\xff\x00binary")

    svc = WorkspaceFileService()

    # Tree skips heavy dirs and sorts dirs before files alphabetically.
    tree = svc.list_tree(root, max_depth=3, max_entries=100)
    top_names = [entry["name"] for entry in tree["entries"]]
    assert top_names == ["src", "pixel.png", "raw.bin", "README.md"]
    assert tree["entries"][0]["isDir"] is True
    assert [child["name"] for child in tree["entries"][0]["children"]] == ["main.py"]
    assert tree["truncated"] is False

    # Text file read with offset & limit.
    text_doc = svc.read_file(root, "src/main.py", offset=2, limit=2)
    assert text_doc["binary"] is False
    assert text_doc["language"] == "python"
    assert text_doc["relPath"] == "src/main.py"
    assert text_doc["totalLines"] == 4
    assert text_doc["offset"] == 2
    assert text_doc["lines"] == [{"line": 2, "text": "line2"}, {"line": 3, "text": "line3"}]
    assert text_doc["content"] == "line2\nline3"

    # Raster image read returns base64 dataUrl.
    img_doc = svc.read_file(root, "pixel.png")
    assert img_doc["binary"] is True
    assert img_doc["mimeType"] == "image/png"
    assert img_doc["dataUrl"].startswith("data:image/png;base64,")
    assert base64.b64decode(img_doc["dataUrl"].split(",", 1)[1]) == TINY_PNG_BYTES

    # Non-image binary read.
    bin_doc = svc.read_file(root, "raw.bin")
    assert bin_doc["binary"] is True
    assert bin_doc["lines"] == []
    assert "dataUrl" not in bin_doc

    # Path traversal / sandbox escape denials.
    for bad in ("../secret.txt", "../../secret.txt", str(outside), "src/../../secret.txt"):
        with pytest.raises(HarnessError) as read_exc:
            svc.read_file(root, bad)
        assert read_exc.value.code == "FS_SANDBOX_DENIED"

        with pytest.raises(HarnessError) as tree_exc:
            svc.list_tree(root, rel_path=bad)
        assert tree_exc.value.code == "FS_SANDBOX_DENIED"

    # Live change subscription + unsubscribe.
    received: list[dict[str, Any]] = []
    unsub = svc.subscribe_changes("sess-1", received.append)
    ev1 = svc.record_change("sess-1", "src/main.py", "modified")
    assert len(received) == 1
    assert received[0] == ev1
    unsub()
    svc.record_change("sess-1", "README.md", "modified")
    assert len(received) == 1
    assert len(svc.list_changes("sess-1")) == 2


# ---------------------------------------------------------------------------
# 5. TerminalManager lifecycle, command round-trip, and ring buffer
# ---------------------------------------------------------------------------


def test_terminal_manager_lifecycle_and_roundtrip(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = TerminalManager(history_limit_bytes=4096)
        term = await manager.create("sess-term", cwd=str(tmp_path), cols=90, rows=25)
        try:
            assert term.alive is True
            assert term.cols == 90
            assert term.rows == 25
            assert len(manager.list("sess-term")) == 1
            assert manager.get("sess-term", term.id) is term

            chunks: list[str] = []
            got_marker = asyncio.Event()

            async def on_chunk(text: str) -> None:
                chunks.append(text)
                if "PHASE3_TERM_PING" in "".join(chunks):
                    got_marker.set()

            unsub = term.subscribe(on_chunk)
            await manager.resize("sess-term", term.id, 120, 40)
            assert term.cols == 120
            assert term.rows == 40

            await manager.write("sess-term", term.id, _echo_command(term.shell, "PHASE3_TERM_PING"))
            await asyncio.wait_for(got_marker.wait(), timeout=8.0)
            unsub()

            assert "PHASE3_TERM_PING" in term.history()
            assert len(term.history().encode("utf-8")) <= 4096
        finally:
            await manager.close_all()

        assert manager.list("sess-term") == []
        assert term.alive is False

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 6. FastAPI routes + Terminal WebSocket via TestClient
# ---------------------------------------------------------------------------


@pytest.fixture()
def phase3_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)

    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.md").write_text("# Notes\nHello Phase 3\n", encoding="utf-8")
    (workspace / "logo.png").write_bytes(TINY_PNG_BYTES)
    (tmp_path / "outside.txt").write_text("DO NOT LEAK", encoding="utf-8")

    state = build_state(home)
    state.settings.provider = "mock"
    state.settings.model = "mock-echo"
    state.settings.cwd = str(workspace)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            manager = getattr(state, "terminals", None)
            if isinstance(manager, TerminalManager):
                await manager.close_all()
            state.close()

    app = FastAPI(lifespan=lifespan)
    app.state.dsh = state
    app.include_router(sessions_router)
    app.include_router(workspace_router)
    app.include_router(terminal_router)

    with TestClient(app) as client:
        yield client, state, workspace


def test_workspace_and_file_routes(
    phase3_client: tuple[TestClient, Any, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _state, workspace = phase3_client

    # Workspaces CRUD.
    res = client.get("/api/workspaces")
    assert res.status_code == 200
    assert res.json() == {"workspaces": []}

    created = client.post("/api/workspaces", json={"rootPath": str(workspace), "name": "Demo"})
    assert created.status_code == 200, created.text
    ws_id = created.json()["workspace"]["id"]
    assert created.json()["workspace"]["name"] == "Demo"

    # Dedup POST returns same id.
    dedup = client.post("/api/workspaces", json={"rootPath": str(workspace)})
    assert dedup.status_code == 200
    assert dedup.json()["workspace"]["id"] == ws_id

    # PATCH updates metadata.
    patched = client.patch(f"/api/workspaces/{ws_id}", json={"pinned": True, "name": "Demo Renamed"})
    assert patched.status_code == 200
    assert patched.json()["workspace"]["pinned"] is True
    assert patched.json()["workspace"]["name"] == "Demo Renamed"

    # Directory browse route.
    browse = client.get("/api/directories/browse", params={"path": str(workspace.parent)})
    assert browse.status_code == 200
    assert any(entry["name"] == "workspace" for entry in browse.json()["entries"])

    # Open-in-app routes (mock Popen so no GUI pops up).
    apps_res = client.get("/api/open-in-app/apps")
    assert apps_res.status_code == 200
    apps = apps_res.json()["apps"]
    assert len(apps) >= 1

    popen_mock = MagicMock()
    monkeypatch.setattr("dsh.workspace.store.subprocess.Popen", popen_mock)
    open_res = client.post(
        "/api/open-in-app/open",
        json={"path": str(workspace), "appId": apps[0]["id"]},
    )
    assert open_res.status_code == 200
    assert open_res.json()["ok"] is True
    popen_mock.assert_called_once()

    # Session-scoped file tree & read routes.
    sess_res = client.post("/api/sessions", json={"cwd": str(workspace)})
    assert sess_res.status_code == 200
    session_id = sess_res.json()["session"]["header"]["id"]
    second_session = client.post("/api/sessions", json={"cwd": str(workspace)})
    assert second_session.status_code == 200
    assert second_session.json()["session"]["header"]["id"] != session_id
    assert [item["id"] for item in client.get("/api/workspaces").json()["workspaces"]] == [ws_id]

    tree_res = client.get(f"/api/sessions/{session_id}/files/tree", params={"depth": 2})
    assert tree_res.status_code == 200
    names = [entry["name"] for entry in tree_res.json()["entries"]]
    assert names == ["logo.png", "notes.md"]

    read_md = client.get(f"/api/sessions/{session_id}/files/read", params={"path": "notes.md"})
    assert read_md.status_code == 200
    assert read_md.json()["content"] == "# Notes\nHello Phase 3"
    assert read_md.json()["language"] == "markdown"

    read_img = client.get(f"/api/sessions/{session_id}/files/read", params={"path": "logo.png"})
    assert read_img.status_code == 200
    assert read_img.json()["dataUrl"].startswith("data:image/png;base64,")

    # Path traversal rejected with 403 FS_SANDBOX_DENIED.
    escape_res = client.get(
        f"/api/sessions/{session_id}/files/read",
        params={"path": "../outside.txt"},
    )
    assert escape_res.status_code == 403
    assert escape_res.json()["error"]["code"] == "FS_SANDBOX_DENIED"

    # Delete workspace.
    del_res = client.delete(f"/api/workspaces/{ws_id}")
    assert del_res.status_code == 200
    assert del_res.json() == {"ok": True}
    assert client.delete(f"/api/workspaces/{ws_id}").status_code == 404


def test_terminal_routes_and_websocket_replay(
    phase3_client: tuple[TestClient, Any, Path],
) -> None:
    client, _state, workspace = phase3_client

    sess_res = client.post("/api/sessions", json={"cwd": str(workspace)})
    assert sess_res.status_code == 200
    session_id = sess_res.json()["session"]["header"]["id"]

    # Create terminal.
    create_res = client.post(
        f"/api/sessions/{session_id}/terminals",
        json={"cols": 100, "rows": 30},
    )
    assert create_res.status_code == 200, create_res.text
    term_info = create_res.json()["terminal"]
    term_id = term_info["id"]
    shell_path = term_info["shell"]

    # List terminals.
    list_res = client.get(f"/api/sessions/{session_id}/terminals")
    assert list_res.status_code == 200
    assert [item["id"] for item in list_res.json()["terminals"]] == [term_id]

    # Connect via WebSocket, resize, send command, and verify live output.
    ws_url = f"/api/sessions/{session_id}/terminals/{term_id}/ws"
    with client.websocket_connect(ws_url) as ws:
        ws.send_text(json.dumps({"type": "resize", "cols": 132, "rows": 42}))
        ws.send_text(json.dumps({"type": "input", "data": _echo_command(shell_path, "WS_ROUNDTRIP_OK")}))

        collected = ""
        deadline = time.monotonic() + 8.0
        while "WS_ROUNDTRIP_OK" not in collected and time.monotonic() < deadline:
            frame = ws.receive_json()
            if frame.get("type") == "output":
                collected += frame.get("data", "")
        assert "WS_ROUNDTRIP_OK" in collected

    # Verify resize persisted on terminal metadata.
    refreshed = client.get(f"/api/sessions/{session_id}/terminals").json()["terminals"][0]
    assert refreshed["cols"] == 132
    assert refreshed["rows"] == 42

    # Reconnect a new WebSocket client and verify buffered history replay.
    with client.websocket_connect(ws_url) as ws2:
        initial = ws2.receive_json()
        assert initial["type"] == "output"
        assert "WS_ROUNDTRIP_OK" in initial["data"]

    # Delete terminal.
    del_res = client.delete(f"/api/sessions/{session_id}/terminals/{term_id}")
    assert del_res.status_code == 200
    assert del_res.json() == {"ok": True}
    assert client.get(f"/api/sessions/{session_id}/terminals").json()["terminals"] == []

    # Connecting to a nonexistent terminal returns an error frame and closes cleanly.
    with client.websocket_connect(f"/api/sessions/{session_id}/terminals/does-not-exist/ws") as bad_ws:
        err_frame = bad_ws.receive_json()
        assert err_frame["type"] == "error"
        assert err_frame["error"]["code"] == "TERMINAL_NOT_FOUND"


def test_ring_buffer_truncation_and_tree_bounds(tmp_path: Path) -> None:
    # Tree max_depth and max_entries enforcement.
    deep = tmp_path / "a" / "b" / "c"
    deep.mkdir(parents=True)
    for idx in range(5):
        (tmp_path / f"f{idx}.txt").write_text("x", encoding="utf-8")
    (deep / "leaf.txt").write_text("deep", encoding="utf-8")

    svc = WorkspaceFileService()
    shallow = svc.list_tree(tmp_path, max_depth=1, max_entries=100)
    assert shallow["entries"][0]["name"] == "a"
    assert shallow["entries"][0]["children"] == []

    capped = svc.list_tree(tmp_path, max_depth=3, max_entries=3)
    assert capped["truncated"] is True
    assert capped["totalEntries"] == 3

    # Ring buffer trims older chunks while preserving tail bytes within limit.
    from dsh.terminal import TerminalSession

    term = TerminalSession(
        terminal_id="term_ring",
        session_id="sess",
        cwd=str(tmp_path),
        shell="mock",
        cols=80,
        rows=24,
        history_limit_bytes=1024,
    )
    for i in range(40):
        term._append_history(f"chunk-{i:02d}-" + ("x" * 50) + "\n")
    hist = term.history()
    assert len(hist.encode("utf-8")) <= 1024
    assert "chunk-39-" in hist
    assert "chunk-00-" not in hist


def test_standalone_routers_lazy_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "standalone-home"
    monkeypatch.setenv("DSH_FASTAPI_HOME", str(home))
    app = FastAPI()
    app.include_router(workspace_router)
    app.include_router(terminal_router)

    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()

    with TestClient(app) as client:
        assert client.get("/api/workspaces").json() == {"workspaces": []}
        created = client.post("/api/workspaces", json={"rootPath": str(ws_dir)})
        assert created.status_code == 200
        assert client.get("/api/open-in-app/apps").status_code == 200
        assert client.get("/api/sessions/any-session/terminals").json() == {"terminals": []}

    assert WorkspaceStore(home).list()[0].to_dict() == created.json()["workspace"]

