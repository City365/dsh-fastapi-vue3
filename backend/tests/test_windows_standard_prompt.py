"""Check Windows Standard's live system prompt contributions."""

import sys
from pathlib import Path

import pytest

from dsh.context.windows_standard_prompt import WindowsStandardPromptAssembler
from dsh.server.state import build_state


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Standard composition")
async def test_standard_prompt_uses_visible_tools_and_current_session_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DSH_FASTAPI_PUBLIC_URL", raising=False)
    state = build_state(tmp_path / "home")
    try:
        session = state.create_session(cwd=str(tmp_path), agent_preset="standard", provider="mock", model="mock-echo")
        agent = state.agent_for(session.id)
        assembler = agent._prompt
        assert isinstance(assembler, WindowsStandardPromptAssembler)
        schemas = agent._effective_schemas()
        first = agent._assemble_prompt(schemas)
        assert first.startswith(
            "You are an AI agent powered by DeepSeek Harness.\n\n"
            "You are a coding agent powered by the mock-echo model."
        )
        sections = {part.name: part for part in assembler.ordered_sections(schemas, "current-route")}
        assert "current-route" in sections["deployment:persona-prefix"].text
        assert "Environment:" not in first and "Available tools:" not in first
        assert "tool:workflow" not in sections
        assert "app:web-surface" not in sections

        state.record_web_listener(("127.0.0.1", 51318), "http")
        state.plan_manager.enter(session.id, "Make a safe plan")
        stripped = [tool for tool in schemas if tool.name not in ("read", "web_fetch")]
        active = {part.name: part.text for part in assembler.ordered_sections(stripped, "current-route")}
        assert "app:web-surface" in active and "51318" not in active["app:web-surface"]
        assert "plan:policy" in active
        assert list(active).index("plan:policy") < list(active).index("tool:pwsh")
        assert "context:file-reference" not in active and "tool:read" not in active
        assert "Use read on" not in active["tool:grep"]
        assert "Follow up with web_fetch" not in active["tool:web_search"]

        for preset in ("ptc", "cordis"):
            other = state.create_session(cwd=str(tmp_path), agent_preset=preset, provider="mock", model="mock-echo")
            driver = state.agent_for(other.id)
            assert not isinstance(driver._prompt, WindowsStandardPromptAssembler)
            assert "Available tools:" in driver._assemble_prompt(driver._effective_schemas())
    finally:
        await state.close_async()
