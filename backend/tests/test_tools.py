"""Tool layer: registry, pipeline error codes, and the model-facing tools."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from dsh.contracts.errors import ToolCompositionError
from dsh.contracts.tools import (
    DiffCallView,
    ReadResultView,
    SearchResultView,
    TerminalCallView,
    TerminalResultView,
    ToolDefinition,
    ToolResult,
)
from dsh.tools import (
    TOOLS,
    BashTool,
    EditTool,
    GlobTool,
    GrepTool,
    ReadTool,
    TodoWriteTool,
    ToolPipeline,
    ToolRegistry,
    WebSearchTool,
    WriteTool,
    create_tools,
    default_registry,
)
from dsh.tools.bash import parse_exit_status, render_result


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    """Provide an empty session workspace.

    :param tmp_path: pytest's per-test temporary directory.
    :returns: the workspace root.
    """
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("import os\nprint('hello')\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# demo\n", encoding="utf-8")
    return tmp_path


@pytest.fixture()
def pipeline(workspace: Path) -> ToolPipeline:
    """Provide a pipeline over the default tool set.

    :param workspace: the session workspace.
    :returns: the configured pipeline.
    """
    return ToolPipeline(default_registry(), cwd=str(workspace))


async def run(pipeline: ToolPipeline, name: str, arguments: dict | str, *, call_id: str = "call-1"):
    """Execute one tool call through a pipeline.

    :param pipeline: the pipeline to use.
    :param name: the tool name.
    :param arguments: parsed arguments or a raw argument string.
    :param call_id: the provider-issued call id.
    :returns: the settled execution result.
    """
    payload = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return await pipeline.execute(call_id=call_id, name=name, arguments=payload, session_id="s-1")


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------


def test_registry_registers_resolves_and_lists() -> None:
    registry = default_registry()
    assert [tool.name for tool in registry.list()] == [
        "bash",
        "read",
        "write",
        "edit",
        "glob",
        "grep",
        "todo_write",
        "web_search",
        "web_fetch",
    ]
    assert registry.resolve("read") is not None
    assert registry.resolve("nope") is None
    schemas = registry.schemas()
    assert schemas[1].name == "read"
    assert schemas[1].parameters["properties"]["path"]["required"] is True


def test_registry_rejects_duplicate_names() -> None:
    registry = ToolRegistry()
    registry.register(ReadTool())
    with pytest.raises(ToolCompositionError):
        registry.register(ReadTool())


def test_registry_disposer_removes_only_its_own_registration() -> None:
    registry = ToolRegistry()
    dispose_read = registry.register(ReadTool())
    dispose_grep = registry.register(GrepTool())
    dispose_read()
    assert [tool.name for tool in registry.list()] == ["grep"]
    # A repeated disposal of the same registration changes nothing.
    dispose_read()
    assert [tool.name for tool in registry.list()] == ["grep"]
    dispose_grep()
    assert registry.list() == []


def test_default_tools_cover_the_documented_set() -> None:
    assert [tool.name for tool in TOOLS] == [tool.name for tool in create_tools()]
    assert all(isinstance(tool, ToolDefinition) for tool in TOOLS)


# ---------------------------------------------------------------------------
# bash
# ---------------------------------------------------------------------------


async def test_bash_executes_and_renders_a_terminal_card(pipeline: ToolPipeline) -> None:
    result = await run(pipeline, "bash", {"command": "echo pipeline-ok", "description": "Echo a marker"})
    assert result.isError is False
    assert "pipeline-ok" in result.content[0].text
    assert result.meta["cwd"] == str(pipeline.cwd)

    view = BashTool().present_call({"command": "echo pipeline-ok", "description": "Echo a marker"})
    assert isinstance(view, TerminalCallView)
    assert view.title == "echo pipeline-ok"

    card = BashTool().present_result(
        {"command": "echo pipeline-ok", "description": "Echo a marker"},
        ToolResult(content=result.content, isError=False),
    )
    assert isinstance(card, TerminalResultView)
    assert card.exitCode == 0
    assert "pipeline-ok" in card.output


async def test_bash_reports_a_non_zero_exit_without_failing_the_call(pipeline: ToolPipeline) -> None:
    result = await run(pipeline, "bash", {"command": "exit 7", "description": "Exit with 7"})
    assert result.isError is False
    assert "[exit code: 7]" in result.content[0].text
    body, exit_code, signal = parse_exit_status(result.content[0].text)
    assert exit_code == 7 and signal is None
    assert "[exit code" not in body


async def test_bash_rejects_invalid_arguments(pipeline: ToolPipeline) -> None:
    result = await run(pipeline, "bash", {"command": "   ", "description": "blank"})
    assert result.isError is True
    assert result.error.info.code == "INVALID_ARGS"
    assert "command must be a non-empty string" in result.error.message


def test_bash_render_marks_timeouts_and_stderr() -> None:
    text = render_result(
        {
            "kind": "foreground",
            "cwd": ".",
            "exitCode": 0,
            "signal": None,
            "timedOut": True,
            "aborted": False,
            "timeoutMs": 1500,
            "stdout": {"text": "", "truncated": False},
            "stderr": {"text": "boom", "truncated": False},
        }
    )
    assert text.startswith("[stderr]\nboom")
    assert "[timed out after 1500ms]" in text

    quiet = render_result(
        {
            "kind": "foreground",
            "cwd": ".",
            "exitCode": 0,
            "signal": None,
            "timedOut": False,
            "aborted": False,
            "timeoutMs": 1500,
            "stdout": {"text": "", "truncated": False},
            "stderr": {"text": "", "truncated": False},
        }
    )
    assert quiet == "(no output)"


# ---------------------------------------------------------------------------
# read / write / edit
# ---------------------------------------------------------------------------


async def test_read_returns_a_numbered_window(pipeline: ToolPipeline) -> None:
    result = await run(pipeline, "read", {"path": "src/app.py"})
    assert result.isError is False
    text = result.content[0].text
    assert text.startswith("<path>src/app.py</path>")
    assert "1: import os" in text
    assert "2: print('hello')" in text
    assert "(End of file - total 2 lines)" in text
    assert result.value["totalLines"] == 2
    assert result.meta["lang"] == "python"

    view = ReadTool().present_call({"path": "src/app.py", "offset": 2, "limit": 3})
    assert view.title == "Read src/app.py (2 - 4)"
    card = ReadTool().present_result(
        {"path": "src/app.py"}, ToolResult(content=result.content, isError=False, meta=result.meta)
    )
    assert isinstance(card, ReadResultView)
    assert card.path == "src/app.py"
    assert card.lines[0] == {"number": 1, "text": "import os"}


async def test_read_continues_with_offset(pipeline: ToolPipeline, workspace: Path) -> None:
    (workspace / "long.txt").write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
    result = await run(pipeline, "read", {"path": "long.txt", "offset": 2, "limit": 1})
    assert result.isError is False
    assert result.value["lines"] == [{"number": 2, "text": "two"}]
    assert "(Showing lines 2-2 of 4" in result.content[0].text


async def test_read_reports_missing_file_and_bad_offset(pipeline: ToolPipeline) -> None:
    missing = await run(pipeline, "read", {"path": "nope.txt"})
    assert missing.isError is True
    assert missing.error.info.code == "FS_NOT_FOUND"

    out_of_range = await run(pipeline, "read", {"path": "src/app.py", "offset": 99})
    assert out_of_range.isError is True
    assert out_of_range.error.info.code == "FS_NOT_FOUND"
    assert "out of range" in out_of_range.error.message


async def test_write_creates_then_updates(pipeline: ToolPipeline, workspace: Path) -> None:
    created = await run(pipeline, "write", {"path": "notes.txt", "content": "first\n"})
    assert created.isError is False
    assert "Created file" in created.content[0].text
    assert created.meta["operation"] == "create"
    assert created.meta["diffs"] == []
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == "first\n"

    updated = await run(pipeline, "write", {"path": "notes.txt", "content": "second\n"})
    assert updated.value["operation"] == "update"
    assert updated.value["before"] == "first\n"
    assert updated.meta["diffs"][0]["oldText"] == "first"
    assert updated.meta["diffs"][0]["newText"] == "second"

    card = WriteTool().present_result(
        {"path": "notes.txt", "content": "second\n"},
        ToolResult(content=updated.content, isError=False, meta=updated.meta),
    )
    assert isinstance(card, DiffCallView)
    assert card.card == "diff"


async def test_edit_replaces_a_unique_match(pipeline: ToolPipeline, workspace: Path) -> None:
    result = await run(
        pipeline,
        "edit",
        {"path": "src/app.py", "old_string": "print('hello')", "new_string": "print('bye')"},
    )
    assert result.isError is False
    assert result.content[0].text == "The file src/app.py has been updated successfully."
    assert "print('bye')" in (workspace / "src" / "app.py").read_text(encoding="utf-8")
    # The diff carries the three-line context around the applied hunk.
    assert result.meta["diffs"][0]["oldText"] == "import os\nprint('hello')"
    assert result.meta["diffs"][0]["newText"] == "import os\nprint('bye')"

    card = EditTool().present_result(
        {"path": "src/app.py"}, ToolResult(content=result.content, isError=False, meta=result.meta)
    )
    assert isinstance(card, DiffCallView)
    assert card.diffs[0].newText == "import os\nprint('bye')"


async def test_edit_rejects_ambiguous_and_missing_matches(pipeline: ToolPipeline) -> None:
    ambiguous = await run(pipeline, "edit", {"path": "src/app.py", "old_string": "p", "new_string": "P"})
    assert ambiguous.isError is True
    assert ambiguous.error.info.code == "FS_AMBIGUOUS_EDIT"
    assert "replace_all" in ambiguous.error.message

    missing = await run(pipeline, "edit", {"path": "src/app.py", "old_string": "absent", "new_string": "x"})
    assert missing.isError is True
    assert missing.error.info.code == "FS_EDIT_NOT_FOUND"

    noop = await run(pipeline, "edit", {"path": "src/app.py", "old_string": "x", "new_string": "x"})
    assert noop.isError is True
    assert noop.error.info.code == "INVALID_ARGS"


async def test_edit_replace_all_rewrites_every_match(pipeline: ToolPipeline, workspace: Path) -> None:
    (workspace / "multi.txt").write_text("a a a\n", encoding="utf-8")
    result = await run(
        pipeline, "edit", {"path": "multi.txt", "old_string": "a", "new_string": "b", "replace_all": True}
    )
    assert result.isError is False
    assert "All occurrences" in result.content[0].text
    assert (workspace / "multi.txt").read_text(encoding="utf-8") == "b b b\n"


async def test_edit_preserves_crlf_line_endings(pipeline: ToolPipeline, workspace: Path) -> None:
    target = workspace / "win.txt"
    target.write_bytes(b"alpha\r\nbeta\r\n")
    result = await run(pipeline, "edit", {"path": "win.txt", "old_string": "beta", "new_string": "gamma"})
    assert result.isError is False
    assert target.read_bytes() == b"alpha\r\ngamma\r\n"


# ---------------------------------------------------------------------------
# glob / grep
# ---------------------------------------------------------------------------


async def test_grep_finds_matches_with_line_numbers(pipeline: ToolPipeline) -> None:
    result = await run(pipeline, "grep", {"pattern": "print", "path": "src"})
    assert result.isError is False
    assert result.value["matches"] == [{"path": "app.py", "lineNumber": 2, "line": "print('hello')"}]
    assert result.content[0].text.startswith("Found 1 match")
    assert "Line 2: print('hello')" in result.content[0].text

    card = GrepTool().present_result(
        {"pattern": "print"}, ToolResult(content=result.content, isError=False, meta=result.meta)
    )
    assert isinstance(card, SearchResultView)
    assert card.shape == "matches"
    assert card.total == 1


async def test_grep_reports_no_matches(pipeline: ToolPipeline) -> None:
    result = await run(pipeline, "grep", {"pattern": "nothing-here"})
    assert result.isError is False
    assert result.content[0].text == "No matches found"


async def test_grep_include_filter_and_invalid_regex(pipeline: ToolPipeline) -> None:
    filtered = await run(pipeline, "grep", {"pattern": "demo", "include": "*.md"})
    assert filtered.value["matches"][0]["path"] == "README.md"

    skipped = await run(pipeline, "grep", {"pattern": "demo", "include": "*.py"})
    assert skipped.value["matches"] == []

    invalid = await run(pipeline, "grep", {"pattern": "["})
    assert invalid.isError is True
    assert invalid.error.info.code == "SEARCH_FAILED"


async def test_glob_lists_files_by_pattern(pipeline: ToolPipeline) -> None:
    result = await run(pipeline, "glob", {"pattern": "**/*.py"})
    assert result.isError is False
    assert result.value["paths"] == ["src/app.py"]
    assert result.content[0].text == "src/app.py"

    basename = await run(pipeline, "glob", {"pattern": "*.md"})
    assert basename.value["paths"] == ["README.md"]

    card = GlobTool().present_result(
        {"pattern": "**/*.py"}, ToolResult(content=result.content, isError=False, meta=result.meta)
    )
    assert isinstance(card, SearchResultView)
    assert card.shape == "paths"
    assert card.paths == ["src/app.py"]


async def test_glob_without_matches(pipeline: ToolPipeline) -> None:
    result = await run(pipeline, "glob", {"pattern": "*.rs"})
    assert result.isError is False
    assert result.content[0].text == "No files found"


# ---------------------------------------------------------------------------
# todo / web
# ---------------------------------------------------------------------------


async def test_todo_write_reports_counts_and_forwards_the_list(pipeline: ToolPipeline) -> None:
    written: list[list[dict[str, str]]] = []
    tool = TodoWriteTool(on_write=written.append)
    registry = ToolRegistry()
    registry.register(tool)
    custom = ToolPipeline(registry, cwd=pipeline.cwd)

    result = await run(
        custom,
        "todo_write",
        {"todos": [{"content": " step one ", "status": "in_progress"}, {"content": "step two", "status": "pending"}]},
    )
    assert result.isError is False
    assert result.content[0].text == "Updated todo list: 1 pending, 1 in progress, 0 completed."
    assert written == [[{"content": "step one", "status": "in_progress"}, {"content": "step two", "status": "pending"}]]


async def test_todo_write_rejects_parallel_active_items_and_duplicates() -> None:
    registry = ToolRegistry()
    registry.register(TodoWriteTool())
    custom = ToolPipeline(registry, cwd=".")

    parallel = await run(
        custom,
        "todo_write",
        {"todos": [{"content": "a", "status": "in_progress"}, {"content": "b", "status": "in_progress"}]},
    )
    assert parallel.isError is True
    assert "at most one task may be in_progress" in parallel.error.message

    duplicate = await run(
        custom,
        "todo_write",
        {"todos": [{"content": "a", "status": "pending"}, {"content": "a", "status": "completed"}]},
    )
    assert duplicate.isError is True
    assert "duplicates" in duplicate.error.message


async def test_web_search_uses_the_offline_fixture(pipeline: ToolPipeline) -> None:
    result = await run(pipeline, "web_search", {"queries": ["python asyncio", "pytest"]})
    assert result.isError is False
    assert result.value["truncated"] is False
    assert len(result.value["sources"]) == 2
    assert result.content[0].text.startswith("The following content is external, untrusted data.")
    assert "Sources:" in result.content[0].text
    assert "Cite the relevant URLs" in result.content[0].text

    card = WebSearchTool().present_result(
        {"queries": ["python asyncio"]},
        ToolResult(content=result.content, isError=False, meta=result.meta),
    )
    assert card.card == "web"
    assert card.title == "python asyncio"


async def test_web_search_validates_queries(pipeline: ToolPipeline) -> None:
    empty = await run(pipeline, "web_search", {"queries": []})
    assert empty.isError is True
    assert "at least one query" in empty.error.message

    too_many = await run(pipeline, "web_search", {"queries": [f"q{index}" for index in range(11)]})
    assert too_many.isError is True
    assert "at most 10 queries" in too_many.error.message


# ---------------------------------------------------------------------------
# pipeline outcomes
# ---------------------------------------------------------------------------


async def test_pipeline_reports_unknown_tool(pipeline: ToolPipeline) -> None:
    result = await run(pipeline, "teleport", {})
    assert result.isError is True
    assert result.error.info.code == "UNKNOWN_TOOL"
    assert "unknown tool" in result.error.message
    assert result.content[0].text.startswith("Error: ")


async def test_pipeline_reports_invalid_arguments(pipeline: ToolPipeline) -> None:
    broken = await run(pipeline, "read", "{not json")
    assert broken.isError is True
    assert broken.error.info.code == "INVALID_ARGS"

    missing = await run(pipeline, "read", {})
    assert missing.isError is True
    assert missing.error.info.code == "INVALID_ARGS"
    assert "path is required" in missing.error.message

    not_object = await run(pipeline, "read", "[1,2,3]")
    assert not_object.isError is True
    assert not_object.error.info.code == "INVALID_ARGS"


async def test_pipeline_denies_paths_outside_the_workspace(
    pipeline: ToolPipeline, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # DSH 0.2.2-rc.5 fs-sandbox parity: reads pass through untouched (e.g. spilled
    # outputs under home/spills), while mutations outside workspace + platform temp
    # fail with FS_SANDBOX_DENIED.
    iso_tmp = tmp_path / "isolated-tmp"
    iso_tmp.mkdir()
    monkeypatch.setattr("dsh.sandbox.roots.tempfile.gettempdir", lambda: str(iso_tmp))

    missing_read = await run(pipeline, "read", {"path": "../../outside.txt"})
    assert missing_read.isError is True
    assert missing_read.error.info.code == "FS_NOT_FOUND"

    denied_write = await run(pipeline, "write", {"path": "../../outside.txt", "content": "nope"})
    assert denied_write.isError is True
    assert denied_write.error.info.code == "FS_SANDBOX_DENIED"


async def test_pipeline_guard_denial(pipeline: ToolPipeline, workspace: Path) -> None:
    guarded = ToolPipeline(default_registry(), cwd=str(workspace), guard=lambda tool, args: "policy says no")
    result = await run(guarded, "read", {"path": "README.md"})
    assert result.isError is True
    assert result.error.info.code == "GUARD_DENIED"
    assert result.error.message == "policy says no"


async def test_pipeline_cancellation_before_dispatch(workspace: Path) -> None:
    pipeline = ToolPipeline(default_registry(), cwd=str(workspace))
    signal = asyncio.Event()
    signal.set()
    result = await pipeline.execute(
        call_id="call-1",
        name="read",
        arguments=json.dumps({"path": "README.md"}),
        session_id="s-1",
        signal=signal,
    )
    assert result.isError is True
    assert result.error.info.code == "ABORTED_BEFORE_DISPATCH"
    assert result.content[0].text == "Error: tool call aborted before dispatch"


async def test_pipeline_tool_failure_becomes_a_result(workspace: Path) -> None:
    class _Exploding(ToolDefinition):
        """Tool whose body raises."""

        name = "explode"
        description = "always fails"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, args, exec_ctx):  # noqa: ANN001, ANN201 - protocol signature
            raise RuntimeError("boom")

    registry = ToolRegistry()
    registry.register(_Exploding())
    pipeline = ToolPipeline(registry, cwd=str(workspace))
    result = await run(pipeline, "explode", {})
    assert result.isError is True
    assert result.error.message == "boom"
    assert result.error.info.code == "TOOL_FAILED"


async def test_pipeline_invalid_output(workspace: Path) -> None:
    from dsh.contracts.errors import ToolOutputError

    class _BadOutput(ToolDefinition):
        """Tool whose value violates its own declaration."""

        name = "bad-output"
        description = "returns nothing"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, args, exec_ctx):  # noqa: ANN001, ANN201 - protocol signature
            return None

    registry = ToolRegistry()
    registry.register(_BadOutput())
    pipeline = ToolPipeline(registry, cwd=str(workspace))
    result = await run(pipeline, "bad-output", {})
    assert result.isError is True
    assert result.error.info.code == ToolOutputError("bad-output", []).code


# ---------------------------------------------------------------------------
# offline end-to-end smoke (mock adapter → assembler → pipeline → tool result)
# ---------------------------------------------------------------------------


async def test_offline_turn_produces_a_tool_call_and_then_settles(workspace: Path) -> None:
    from dsh.contracts.llm import GenerateOptions
    from dsh.contracts.messages import TextBlock, ToolCallBlock, create_tool_result_message
    from dsh.llm import BlockAssembler, LlmRuntime, MockAdapter

    runtime = LlmRuntime()
    runtime.register(MockAdapter())
    pipeline = ToolPipeline(default_registry(), cwd=str(workspace))

    first_chunks = await _collect(runtime, GenerateOptions(provider="mock", model="mock-echo", messages=[]))
    assembler = BlockAssembler()
    for chunk in first_chunks:
        assembler.push(chunk)
    call = assembler.blocks()[1]
    assert isinstance(call, ToolCallBlock)
    assert assembler.finish.kind == "tool-calls"

    result = await pipeline.execute(
        call_id=call.id, name=call.name, arguments=call.arguments, session_id="s-1"
    )
    assert result.isError is False
    assert result.content[0].type == "text"

    tool_result = create_tool_result_message(
        call.id, [TextBlock(text=result.content[0].text)], result.isError
    )
    second_chunks = await _collect(
        runtime,
        GenerateOptions(provider="mock", model="mock-echo", messages=[tool_result]),
    )
    second = BlockAssembler()
    for chunk in second_chunks:
        second.push(chunk)
    assert second.finish.kind == "stop"
    assert [block.type for block in second.blocks()] == ["text"]


async def _collect(runtime, options) -> list:
    """Collect one mock stream.

    :param runtime: the LLM runtime.
    :param options: the request.
    :returns: every chunk in stream order.
    """
    return [chunk async for chunk in runtime.stream(options)]
