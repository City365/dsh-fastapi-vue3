"""Regenerate stored session titles with the current derivation.

Existing sessions keep whatever title was written first, so a change to the
derivation rule (or a session written before titles existed) needs one explicit
pass. This rewrites ``header.json`` in place and prints the diff.

Usage::

    python scripts/retitle.py                 # rewrite
    python scripts/retitle.py --dry-run       # report only
    python scripts/retitle.py --home DIR      # alternative harness home
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dsh.contracts.messages import extract_text_content  # noqa: E402
from dsh.session.persistence_jsonl import JsonlSessionStore  # noqa: E402
from dsh.session.title import TITLE_FALLBACK_MAX_BYTES, smart_title  # noqa: E402


def _default_home() -> Path:
    """Resolve the sessions root the server uses.

    :returns: ``$DSH_HOME/sessions``, else ``<repo>/.dsh-home/sessions``.
    """
    configured = os.environ.get("DSH_HOME")
    base = Path(configured) if configured else Path(__file__).resolve().parents[1] / ".dsh-home"
    return base / "sessions"


def main(argv: list[str]) -> int:
    """Retitle every stored session whose derived title differs.

    :param argv: command-line arguments.
    :returns: process exit code.
    """
    parser = argparse.ArgumentParser(description="Regenerate session titles")
    parser.add_argument("--home", default=None, help="sessions root (default: ~/.dsh-py/sessions)")
    parser.add_argument("--dry-run", action="store_true", help="report without writing")
    args = parser.parse_args(argv)

    root = Path(args.home) if args.home else _default_home()
    if not root.is_dir():
        print(f"no sessions root at {root}", file=sys.stderr)
        return 1

    store = JsonlSessionStore(root)
    changed = 0
    scanned = 0
    for summary in store.list(limit=10_000):
        scanned += 1
        session = store.open(summary.id)
        if session is None:
            continue
        derived = None
        prompt = None
        for event in session.events:
            if getattr(event, "type", None) != "user/message":
                continue
            source = getattr(event.data, "source", None)
            if getattr(source, "kind", None) != "user":
                continue
            prompt = extract_text_content(event.data.content)
            derived = smart_title(prompt, TITLE_FALLBACK_MAX_BYTES)
            if derived:
                break
        if session.header.titleSource == "user":
            print(f"{session.id[:8]}  skipped (renamed by hand): {summary.title!r}")
            continue
        if not derived or derived == summary.title:
            continue
        existing = summary.title or ""
        # A legacy title written before `titleSource` existed is a prefix of the
        # prompt when this build generated it, and unrelated text when a human
        # renamed the session.
        if session.header.titleSource is None and existing and not prompt.startswith(existing.rstrip("…").rstrip()):
            print(f"{session.id[:8]}  skipped (custom legacy title): {existing!r}")
            continue
        changed += 1
        print(f"{session.id[:8]}  {summary.title!r} -> {derived!r}")
        if not args.dry_run:
            store.set_title(session.id, derived)
    print(f"\n{scanned} sessions scanned, {changed} retitled{' (dry run)' if args.dry_run else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
