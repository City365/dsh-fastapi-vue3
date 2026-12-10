"""Check that every built-in tool projects its card tag onto the durable meta.

Each tool runs through the real :class:`~dsh.tools.pipeline.ToolPipeline`, so
this asserts the wire contract a client reads: ``tool/result.data.meta.card``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from dsh.tools import default_registry  # noqa: E402
from dsh.tools.pipeline import ToolPipeline  # noqa: E402

EXPECTED = {
    "bash": "terminal",
    "read": "read",
    "write": "diff",
    "edit": "diff",
    "glob": "search",
    "grep": "search",
    "todo_write": "generic",
    "web_search": "web",
    "web_fetch": "web",
}

CASES = [
    ("bash", {"command": "echo hi", "description": "say hi"}),
    ("read", {"path": "a.py"}),
    ("write", {"path": "b.txt", "content": "x"}),
    ("edit", {"path": "a.py", "old_string": "print(1)", "new_string": "print(2)"}),
    ("glob", {"pattern": "*.py"}),
    ("grep", {"pattern": "print"}),
    ("todo_write", {"todos": [{"content": "x", "status": "pending"}]}),
    ("web_search", {"queries": ["q"]}),
    ("web_fetch", {"url": "https://example.com"}),
]


async def _run() -> int:
    """Run every tool and compare the projected card tags.

    :returns: process exit code.
    """
    root = tempfile.mkdtemp()
    Path(root, "a.py").write_text("print(1)\n", encoding="utf-8")
    pipeline = ToolPipeline(default_registry(), cwd=root)
    failures = 0
    for name, args in CASES:
        result = await pipeline.execute(
            call_id="call", name=name, arguments=json.dumps(args), session_id="s"
        )
        meta = result.meta if not result.isError else {"card": f"<error {result.error}>"}
        card = meta.get("card") if isinstance(meta, dict) else None
        ok = card == EXPECTED[name] and not result.isError
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'}  {name:<12} card={card!r:<12} keys={sorted(meta) if isinstance(meta, dict) else '-'}")
    print(f"\n{len(CASES) - failures}/{len(CASES)} tools project the expected card")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
