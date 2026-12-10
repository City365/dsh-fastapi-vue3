"""Regression tests for Stage 2: automatic skill-catalog publication, updates, and /skill invocation."""

from __future__ import annotations

from pathlib import Path

import pytest

from dsh.contracts import TextBlock, create_user_message
from dsh.server.state import build_state


def _write_skill(root: Path, name: str, description: str, body: str, extra_fm: str = "") -> Path:
    skill_dir = root / ".agents" / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    fm_lines = [f"name: {name}", f"description: {description}"]
    if extra_fm:
        fm_lines.append(extra_fm)
    content = "---\n" + "\n".join(fm_lines) + "\n---\n\n" + body + "\n"
    path = skill_dir / "SKILL.md"
    path.write_text(content, encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_skill_catalog_published_deduped_and_updated_on_change(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _write_skill(workspace, "deploy-helper", "Deploy service safely", "Step 1: run checks.")

    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"

    session = state.create_session(cwd=str(workspace), provider="mock", model="mock-echo")
    agent = state.agent_for(session.id)

    # Turn 1: initial skill-catalog message is injected before step/start
    agent.enqueue(create_user_message([TextBlock(text="hello")]))
    await agent.run()

    catalog_events = [
        ev
        for ev in session.events
        if ev.type == "user/message" and getattr(ev.data.source, "kind", None) == "skill-catalog"
    ]
    assert len(catalog_events) == 1
    first = catalog_events[0].data
    assert first.source.form == "catalog"
    assert first.source.update is None
    assert first.source.entries == [{"name": "deploy-helper", "description": "Deploy service safely"}]
    assert "<available_skills>" in first.content[0].text
    assert "`deploy-helper`" in first.content[0].text

    # Turn 2: unchanged catalog must NOT re-emit
    agent.enqueue(create_user_message([TextBlock(text="second turn")]))
    await agent.run()
    catalog_events = [
        ev
        for ev in session.events
        if ev.type == "user/message" and getattr(ev.data.source, "kind", None) == "skill-catalog"
    ]
    assert len(catalog_events) == 1

    # Turn 3: add a second skill -> emits replacement catalog with update=True
    _write_skill(workspace, "sql-audit", "Audit SQL queries", "Always parameterize SQL.")
    agent.enqueue(create_user_message([TextBlock(text="third turn")]))
    await agent.run()

    catalog_events = [
        ev
        for ev in session.events
        if ev.type == "user/message" and getattr(ev.data.source, "kind", None) == "skill-catalog"
    ]
    assert len(catalog_events) == 2
    second = catalog_events[1].data
    assert second.source.update is True
    assert [e["name"] for e in second.source.entries] == ["deploy-helper", "sql-audit"]
    assert "The available skill catalog changed" in second.content[0].text


@pytest.mark.asyncio
async def test_minimal_preset_suppresses_skill_catalog_and_slash_invocation_works(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _write_skill(
        workspace,
        "manual-only",
        "Triggered by user slash only",
        "Run exact manual procedure.",
        extra_fm="disable-model-invocation: true",
    )
    _write_skill(workspace, "normal-skill", "Model discoverable skill", "Normal instructions.")

    state = build_state(home=tmp_path / "home")
    state.permissions.default_preset = "danger-full-access"

    # Minimal preset: skill tool is filtered out -> no skill-catalog injected
    minimal_sess = state.create_session(
        cwd=str(workspace), provider="mock", model="mock-echo", agent_preset="minimal"
    )
    minimal_agent = state.agent_for(minimal_sess.id)
    minimal_agent.enqueue(create_user_message([TextBlock(text="hi minimal")]))
    await minimal_agent.run()
    assert not any(
        ev.type == "user/message" and getattr(ev.data.source, "kind", None) == "skill-catalog"
        for ev in minimal_sess.events
    )

    # Standard preset: disable-model-invocation skill excluded from catalog,
    # but explicit `/manual-only` user message injects skill-invocation instructions.
    std_sess = state.create_session(cwd=str(workspace), provider="mock", model="mock-echo")
    std_agent = state.agent_for(std_sess.id)
    std_agent.enqueue(create_user_message([TextBlock(text="/manual-only please run this")]))
    await std_agent.run()

    catalog_msgs = [
        ev.data
        for ev in std_sess.events
        if ev.type == "user/message" and getattr(ev.data.source, "kind", None) == "skill-catalog"
    ]
    assert len(catalog_msgs) == 1
    assert [e["name"] for e in catalog_msgs[0].source.entries] == ["normal-skill"]

    invoked_msgs = [
        ev.data
        for ev in std_sess.events
        if ev.type == "user/message" and getattr(ev.data.source, "kind", None) == "skill-invocation"
    ]
    assert len(invoked_msgs) == 1
    assert invoked_msgs[0].source.name == "manual-only"
    assert '<skill_content name="manual-only"' in invoked_msgs[0].content[0].text
    assert "Run exact manual procedure." in invoked_msgs[0].content[0].text
    await state.close_async()
