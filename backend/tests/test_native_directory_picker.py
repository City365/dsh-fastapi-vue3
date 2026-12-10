"""Tests for the OS native directory picker helper and REST route."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dsh.server.app import create_app
from dsh.server.state import build_state
from dsh.workspace.native_picker import pick_native_directory


@pytest.mark.asyncio
async def test_pick_native_directory_win32_select_and_cancel() -> None:
    seen_argv: list[list[str]] = []

    async def fake_ok(argv: list[str]) -> tuple[int, str, str]:
        seen_argv.append(argv)
        return 0, json.dumps({"path": r"D:\projects\demo"}), ""

    res = await pick_native_directory(title="添加工作区", platform_name="win32", runner=fake_ok)
    assert res == {"path": r"D:\projects\demo", "cancelled": False, "available": True}
    assert seen_argv and "添加工作区" in seen_argv[0]

    async def fake_cancel(argv: list[str]) -> tuple[int, str, str]:
        return 0, json.dumps({"path": None}), ""

    res_cancel = await pick_native_directory(platform_name="win32", runner=fake_cancel)
    assert res_cancel == {"path": None, "cancelled": True, "available": True}

    async def fake_fail(argv: list[str]) -> tuple[int, str, str]:
        return 1, "", "no display"

    res_fail = await pick_native_directory(platform_name="win32", runner=fake_fail)
    assert res_fail["available"] is False
    assert res_fail["path"] is None


def test_directories_pick_http_route_with_override(tmp_path: Path) -> None:
    state = build_state(tmp_path)
    app = create_app(state)
    target = tmp_path / "picked-project"
    target.mkdir()

    async def _override(*, title: str | None = None, initial_dir: str | None = None):
        return {"path": str(target), "cancelled": False, "available": True, "title": title}

    app.state.native_directory_picker = _override

    with TestClient(app) as client:
        r = client.post("/api/directories/pick", json={"title": "添加工作区"})
        assert r.status_code == 200
        body = r.json()
        assert body["available"] is True
        assert body["cancelled"] is False
        assert body["path"] == str(target)

        # Alias `/api/fs/pick-directory` works identically
        r2 = client.post("/api/fs/pick-directory", json={})
        assert r2.status_code == 200
        assert r2.json()["path"] == str(target)
