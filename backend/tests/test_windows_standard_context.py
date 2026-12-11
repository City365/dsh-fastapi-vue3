"""Check Windows Standard request contributions through durable session reload."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from dsh.contracts import TextBlock, create_user_message
from dsh.server.state import build_state


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Standard composition")
async def test_standard_context_uses_live_inputs_and_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1_800_000_000_000]
    monkeypatch.setattr("dsh.context.windows_standard.now_ms", lambda: clock[0])
    monkeypatch.setattr("dsh.core.session.now_ms", lambda: clock[0])
    monkeypatch.setenv("DSH_AGENTS_HOME", str(tmp_path / "shared"))
    monkeypatch.setenv("DSH_FASTAPI_STANDARD_SKILL_DIRS", "")
    monkeypatch.setenv("DSH_FASTAPI_STANDARD_TIME_ZONE", "UTC")
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / '.git').mkdir()
    skill = workspace / ".dsh" / "skills" / "fixture-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: fixture-skill\ndescription: First description.\n---\nBody.\n")

    async def prompt(state, sid: str, text: str, zone: str = "Asia/Singapore") -> None:
        message = create_user_message([TextBlock(text=text)], source={
            "kind": "user", "requestId": text, "clientTimeZone": zone,
        })
        state.enqueue(sid, message)
        await state.wait_idle(sid, timeout=5)

    def user_rows(session):
        return [row.data for row in session.events if row.type == "user/message"]

    state = build_state(tmp_path / "home")
    try:
        session = state.create_session(cwd=str(workspace), agent_preset="standard", provider="mock", model="mock-echo")
        sid = session.id
        await prompt(state, sid, "first")
        rows = user_rows(session)
        assert [row.source.kind for row in rows] == ["user", "runtime-context", "skill-catalog", "time-context"]
        assert rows[1].source.sections[0].name == "working-directory:current"
        assert workspace.name in rows[1].content[0].text
        assert rows[2].source.entries == [{"name": "fixture-skill", "description": "First description."}]
        assert "[Asia/Singapore]" in rows[3].content[0].text
        assert "Browser time zone for this request: Asia/Singapore." in rows[3].content[0].text
        await state.flush_session(session)
    finally:
        await state.close_async()

    state = build_state(tmp_path / "home")
    try:
        session = state.session(sid)
        clock[0] += 1_000
        await prompt(state, sid, "second")
        assert [row.source.kind for row in user_rows(session)][4:] == ["user"]

        skill.write_text("---\nname: fixture-skill\ndescription: Updated description.\n---\nBody.\n")
        clock[0] += 600_000
        await prompt(state, sid, "third", "UTC")
        update, reading = user_rows(session)[-2:]
        assert update.source.kind == "skill-catalog" and update.source.update
        assert update.source.entries[0]["description"] == "Updated description."
        assert reading.source.kind == "time-context"
        assert "turn 3, step 1" in reading.content[0].text and "[UTC]" in reading.content[0].text
    finally:
        await state.close_async()
