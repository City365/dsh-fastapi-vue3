"""Report the delivered source scale, grouped by area.

Run from the project root::

    python scripts/scale.py
"""

from __future__ import annotations

import sys
from pathlib import Path

GROUPS: dict[str, tuple[str, ...]] = {
    "backend/dsh": ("backend/dsh/**/*.py",),
    "backend/tests": ("backend/tests/**/*.py",),
    "frontend/src": ("frontend/src/**/*.ts", "frontend/src/**/*.vue", "frontend/src/**/*.css"),
    "frontend/scripts": ("frontend/scripts/**/*.mjs", "frontend/scripts/**/*.json"),
    "scripts": ("scripts/**/*.py", "scripts/**/*.ps1"),
    "docs": ("docs/**/*.md",),
}

SKIP = ("__pycache__", "node_modules", "dist", ".dsh-home")


def main() -> int:
    """Print per-area file and line counts.

    :returns: process exit code.
    """
    root = Path(__file__).resolve().parents[1]
    total_files = 0
    total_lines = 0
    for name, patterns in GROUPS.items():
        files: list[Path] = []
        for pattern in patterns:
            files.extend(root.glob(pattern))
        files = sorted({path for path in files if not any(part in SKIP for part in path.parts)})
        lines = sum(len(path.read_text(encoding="utf-8", errors="ignore").splitlines()) for path in files)
        total_files += len(files)
        total_lines += lines
        print(f"{name:<20} {len(files):>4} files {lines:>7} lines")
    print(f"{'TOTAL':<20} {total_files:>4} files {total_lines:>7} lines")
    return 0


if __name__ == "__main__":
    sys.exit(main())
