"""Print the exact failure text the todo tool returns for each rejected input.

The frontend smoke asserts these strings, so they must come from the real
pipeline rather than from a description of it.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dsh.tools import default_registry  # noqa: E402
from dsh.tools.pipeline import ToolPipeline  # noqa: E402

CASES = {
    "two in_progress": {"todos": [
        {"content": "a", "status": "in_progress"},
        {"content": "b", "status": "in_progress"},
    ]},
    "duplicate content": {"todos": [
        {"content": "same", "status": "pending"},
        {"content": "same", "status": "pending"},
    ]},
    "bad status": {"todos": [{"content": "a", "status": "doing"}]},
    "empty content": {"todos": [{"content": "  ", "status": "pending"}]},
}


async def _run() -> None:
    """Execute every rejected input and print its exact message."""
    pipeline = ToolPipeline(default_registry(), cwd=tempfile.mkdtemp())
    for label, args in CASES.items():
        result = await pipeline.execute(
            call_id="c", name="todo_write", arguments=json.dumps(args), session_id="s"
        )
        text = result.content[0].text if result.content else ""
        error = result.error
        print(f"--- {label}")
        print(f"    isError = {result.isError}")
        print(f"    error   = {error.model_dump(exclude_none=True) if error else None}")
        print(f"    text    = {text!r}")


if __name__ == "__main__":
    asyncio.run(_run())
