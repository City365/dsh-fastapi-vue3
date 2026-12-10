"""Tests for the adapted ``dsh-context`` (v0.81.0) plugin routes & /context command."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from dsh.server.app import create_app
from dsh.server.state import build_state


def _make_client(tmp_path: Path) -> tuple[TestClient, Any]:
    state = build_state(home=tmp_path)
    app = create_app(state)
    return TestClient(app), state


def test_context_config_crud(tmp_path: Path) -> None:
    client, _state = _make_client(tmp_path)
    r0 = client.get("/api/plugins/dsh-context/config")
    assert r0.status_code == 200
    body0 = r0.json()
    assert body0["version"] == "0.81.0"
    assert body0["config"]["enabled"] is True
    assert body0["config"]["defaultOverviewRange"] == "7d"

    r1 = client.put(
        "/api/plugins/dsh-context/config",
        json={
            "enabled": False,
            "defaultOverviewRange": "30d",
            "promptPrefix": "Keep answers concise.",
            "promptSuffix": "Always cite file paths.",
        },
    )
    assert r1.status_code == 200
    cfg = r1.json()["config"]
    assert cfg["enabled"] is False
    assert cfg["defaultOverviewRange"] == "30d"
    assert cfg["promptPrefix"] == "Keep answers concise."
    assert cfg["promptSuffix"] == "Always cite file paths."

    r2 = client.get("/api/plugins/dsh-context/config")
    assert r2.status_code == 200
    assert r2.json()["config"] == cfg


def test_context_overview_detail_and_slash_command(tmp_path: Path) -> None:
    client, state = _make_client(tmp_path)
    created = client.post("/api/sessions", json={"title": "上下文分析测试", "cwd": str(tmp_path)})
    assert created.status_code in (200, 201)
    hdr = created.json()["session"]["header"]
    sid = hdr.get("id") or hdr.get("sessionId")
    assert sid

    # Append representative v4 session events directly so analyzer computes real metrics.
    sess = state.session(sid)
    sess.append(
        "system/message",
        {
            "turn": 0,
            "step": 0,
            "message": {
                "id": "m-sys-1",
                "role": "system",
                "content": [{"type": "text", "text": "You are a helpful coding assistant."}],
                "source": {"kind": "system-prompt"},
            },
        },
    )
    sess.append("turn/start", {"turn": 1})
    sess.append(
        "user/message",
        {
            "id": "m-usr-1",
            "role": "user",
            "content": [{"type": "text", "text": "请检查 README.md 并运行 pytest"}],
            "source": {"kind": "user"},
        },
    )
    sess.append("step/start", {"turn": 1, "step": 1})
    sess.append("tool/call", {"turn": 1, "step": 1, "callId": "c1", "name": "read", "arguments": '{"path": "README.md"}'})
    sess.append(
        "tool/result",
        {
            "turn": 1,
            "step": 1,
            "message": {
                "id": "m-tr-1",
                "role": "tool",
                "toolCallId": "c1",
                "isError": False,
                "content": [{"type": "text", "text": "# Hello DSH\nLine 2"}],
                "source": {"kind": "tool", "callId": "c1"},
            },
        },
    )
    sess.append("tool/call", {"turn": 1, "step": 1, "callId": "c2", "name": "bash", "arguments": '{"command": "pytest -q"}'})
    sess.append(
        "tool/result",
        {
            "turn": 1,
            "step": 1,
            "message": {
                "id": "m-tr-2",
                "role": "tool",
                "toolCallId": "c2",
                "isError": False,
                "content": [{"type": "text", "text": "5 passed"}],
                "source": {"kind": "tool", "callId": "c2"},
            },
            "meta": {"exitCode": 0},
        },
    )
    sess.append(
        "assistant/message",
        {
            "turn": 1,
            "step": 1,
            "message": {
                "id": "m-ast-1",
                "role": "assistant",
                "content": [
                    {"type": "reasoning", "text": "Let me review the file and test output."},
                    {"type": "text", "text": "已完成检查，所有 5 个测试通过。"},
                ],
                "source": {"kind": "model", "provider": "deepseek", "model": "deepseek-flash"},
            },
            "usage": {"inputTokens": 2100, "outputTokens": 380, "cacheReadTokens": 2100, "totalTokens": 4580},
        },
    )

    ov_res = client.get("/api/plugins/dsh-context/overview?range=7d")
    assert ov_res.status_code == 200
    ov = ov_res.json()
    assert ov["plugin"]["name"] == "dsh-context"
    assert ov["kpi"]["sessionCount"] >= 1
    assert ov["kpi"]["billedTokens"] >= 4580
    assert ov["kpi"]["cacheHitRate"] == 50.0
    assert len(ov["dailyUsage"]) == 7
    assert len(ov["heatmap"]) == 70
    assert len(ov["composition"]) == 8
    assert len(ov["timing"]["slices"]) == 6
    assert ov["dateRange"]["end"] >= ov["dateRange"]["start"]
    assert any(t["name"] == "read" for t in ov["topTools"])
    assert any(c["program"] == "pytest" for c in ov["topCommands"])

    det_res = client.get(f"/api/plugins/dsh-context/sessions/{sid}")
    assert det_res.status_code == 200
    det = det_res.json()
    assert det["session"]["id"] == sid
    assert det["stats"]["turns"] == 1
    assert det["stats"]["toolCalls"] == 2
    assert det["stats"]["cacheHitRate"] == 50.0
    assert len(det["trend"]) == 1
    assert len(det["browser"]["userMessages"]) == 1
    assert len(det["browser"]["assistantMessages"]) == 1
    assert len(det["browser"]["toolResults"]) == 2
    assert any(f["path"] == "README.md" and f["readCount"] == 1 for f in det["fileActivity"])
    assert det["commands"]["total"] == 1
    assert det["commands"]["okCount"] == 1

    # /context slash command
    cmd_res = client.post(f"/api/sessions/{sid}/commands/context", json={"args": ""})
    assert cmd_res.status_code == 200
    cmd_body = cmd_res.json()
    assert cmd_body["ok"] is True
    assert cmd_body["command"] == "context"
    assert cmd_body["data"]["session"]["id"] == sid

    # Missing session returns 404
    miss = client.get("/api/plugins/dsh-context/sessions/nonexistent-id")
    assert miss.status_code == 404


def test_dynamic_plugin_registry_and_official_converter(tmp_path: Path) -> None:
    client, _state = _make_client(tmp_path)

    # 1. Built-in adapted plugin `dsh-context` is listed with full UI contributions
    res = client.get("/api/plugins")
    assert res.status_code == 200
    plugins = res.json()["plugins"]
    ctx_plugin = next((p for p in plugins if p["id"] == "dsh-context"), None)
    assert ctx_plugin is not None
    assert ctx_plugin["version"] == "0.81.0"
    assert len(ctx_plugin["conversationViews"]) == 2

    # 2. Simulate an official Node/Cordis DSH plugin directory (like `dsh-purge`)
    src = tmp_path / "external_dsh_purge"
    (src / "locale").mkdir(parents=True)
    (src / "package.json").write_text(
        '{"name": "dsh-purge", "version": "0.3.2", "author": "community", "description": "Purge context helper"}',
        encoding="utf-8",
    )
    (src / "locale" / "zh.json").write_text(
        '{"title": "上下文清理", "description": "按需清理冗余工具输出与历史消息。"}',
        encoding="utf-8",
    )

    inst = client.post("/api/plugins/install", json={"path": str(src)})
    assert inst.status_code == 200
    body = inst.json()["plugin"]
    assert body["id"] == "dsh-purge"
    assert body["origin"] == "converted"
    assert body["uiAssetUrl"] == "/api/plugins/dsh-purge/ui/ui.html"
    assert body["conversationViews"][0]["id"] == "plugin:dsh-purge"

    # 3. Converted plugin UI asset is served over HTTP
    ui_res = client.get(body["uiAssetUrl"])
    assert ui_res.status_code == 200
    assert "dsh-purge" in ui_res.text

    # 4. Enable/disable and uninstall
    tog = client.put("/api/plugins/dsh-purge/enabled", json={"enabled": False})
    assert tog.status_code == 200
    assert tog.json()["plugin"]["enabled"] is False

    rm = client.delete("/api/plugins/dsh-purge")
    assert rm.status_code == 200
    assert all(p["id"] != "dsh-purge" for p in rm.json()["plugins"])

