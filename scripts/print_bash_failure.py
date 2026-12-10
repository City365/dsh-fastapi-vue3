"""Print the exact failure record for a rejected ``bash`` call.

The frontend smoke asserts this shape on the ``INVALID_ARGS`` path, so it must
come from the real pipeline.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dsh.tools import default_registry  # noqa: E402
from dsh.tools.pipeline import ToolPipeline  # noqa: E402


async def _run() -> None:
    """Execute one rejected call and print its exact failure record."""
    pipeline = ToolPipeline(default_registry(), cwd=tempfile.mkdtemp())
    result = await pipeline.execute(
        call_id="c", name="bash", arguments='{"command":"echo hi"}', session_id="s"
    )
    print("isError =", result.isError)
    print("error   =", result.error.model_dump(exclude_none=True) if result.error else None)
    print("text    =", result.content[0].text if result.content else None)


if __name__ == "__main__":
    asyncio.run(_run())
