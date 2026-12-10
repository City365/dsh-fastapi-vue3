"""Tests for the Settings -> 内置插件 REST inventory endpoint."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from dsh.server.app import create_app
from dsh.server.state import build_state


def test_builtin_plugins_endpoint_returns_presets_session_and_host_plugins(tmp_path: Path) -> None:
    state = build_state(tmp_path)
    app = create_app(state)
    with TestClient(app) as client:
        res = client.get("/api/plugins/builtin")
        assert res.status_code == 200
        body = res.json()
        assert body["defaultPresetId"] == "standard"
        preset_ids = [p["id"] for p in body["presets"]]
        assert {"standard", "ptc", "minimal", "creative"} <= set(preset_ids)

        session_ids = {p["id"] for p in body["sessionPlugins"]}
        assert {
            "persona",
            "agent-instructions",
            "time-context",
            "tool-bash",
            "tool-pwsh",
            "tool-fs",
            "tool-fs-search",
            "tool-jobs",
            "agent-team",
        } <= session_ids

        host_ids = {p["id"] for p in body["hostPlugins"]}
        assert {"session-persistence", "compaction", "sandbox-policy", "workspace-manager"} <= host_ids
