"""Pure helpers behind the filesystem tools.

Ports the pure halves of ``packages/fs/tool-fs/src/read-render.ts`` and
``packages/fs/tool-fs/src/diff.ts`` plus the ripgrep replacement the search tools
need on a machine without ``rg``.

Deviation: ``glob``/``grep`` walk the workspace with Python's own matching and
regular expressions instead of spawning ripgrep, so no ``rg`` binary, ``--json``
framing, or ``SEARCH_*`` process errors exist. Matching semantics follow the
declared tool contract: a pattern without ``/`` matches the basename at any
depth, ``**`` crosses directories, VCS metadata directories are pruned, and
hidden files are included.
"""

from __future__ import annotations

import difflib
import os
import re
from pathlib import Path
from collections.abc import Callable
from typing import Any, Iterable, Iterator

from .errors import FsError

__all__ = [
    "DIFF_CONTEXT",
    "GLOB_MAX_RESULTS",
    "GREP_MAX_LINE_BYTES",
    "GREP_MAX_MATCHES",
    "VCS_EXCLUDES",
    "compute_hunk_diffs",
    "format_read_output",
    "iter_files",
    "match_glob",
    "read_window",
    "search_files",
]

DIFF_CONTEXT = 3
"""Context lines shown on each side of an applied hunk."""

READ_MAX_LINE_LENGTH = 2_000
"""Default maximum characters returned for a single line."""

READ_MAX_BYTES = 50 * 1024
"""Default maximum bytes returned for the selected lines of one read."""

READ_LIMIT = 2_000
"""Default and maximum number of lines returned by one read call."""

GLOB_MAX_RESULTS = 100
"""Maximum paths one ``glob`` call retains inline."""

GREP_MAX_MATCHES = 250
"""Maximum matches one ``grep`` call retains inline."""

GREP_MAX_LINE_BYTES = 2_000
"""Maximum bytes retained for one matched-line preview."""

VCS_EXCLUDES = (".git", ".svn", ".hg", ".bzr", ".jj", ".sl")
"""Version-control metadata directories discovery never descends into."""

_BINARY_SNIFF_BYTES = 8_192


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


def read_window(
    text: str,
    *,
    offset: int = 1,
    limit: int = READ_LIMIT,
    max_line_length: int = READ_MAX_LINE_LENGTH,
    max_bytes: int = READ_MAX_BYTES,
    display_path: str = "",
) -> dict[str, Any]:
    """Build one bounded, line-numbered window over decoded file text.

    :param text: the whole decoded file text.
    :param offset: 1-based first line to return.
    :param limit: maximum number of lines to return.
    :param max_line_length: maximum characters kept per line.
    :param max_bytes: maximum bytes of selected output.
    :param display_path: path used in the out-of-range failure.
    :returns: ``{lines, totalLines, truncatedByBytes}``.
    :raises FsError: ``FS_NOT_FOUND`` when ``offset`` is past the end of the file.
    """
    lines: list[dict[str, Any]] = []
    total_lines = 0
    output_bytes = 0
    truncated_by_bytes = False
    if text == "":
        if offset > 1:
            raise FsError(f'offset {offset} is out of range for "{display_path}" (0 lines)', "FS_NOT_FOUND")
        return {"lines": [], "totalLines": 0, "truncatedByBytes": False}
    for raw in text.split("\n"):
        total_lines += 1
        wanted = not truncated_by_bytes and total_lines >= offset and len(lines) < limit
        if not wanted:
            continue
        line = raw[:-1] if raw.endswith("\r") else raw
        if len(line) > max_line_length:
            line = f"{line[:max_line_length]}... (line truncated to {max_line_length} chars)"
        size = len(line.encode("utf-8")) + (1 if lines else 0)
        if output_bytes + size > max_bytes:
            truncated_by_bytes = True
            continue
        output_bytes += size
        lines.append({"number": total_lines, "text": line})

    # A trailing newline closes the last line rather than opening an empty one.
    if text.endswith("\n"):
        total_lines -= 1
        lines = [line for line in lines if line["number"] <= total_lines]
    if not truncated_by_bytes and offset > total_lines and not (total_lines == 0 and offset == 1):
        raise FsError(f'offset {offset} is out of range for "{display_path}" ({total_lines} lines)', "FS_NOT_FOUND")
    return {"lines": lines, "totalLines": max(total_lines, 0), "truncatedByBytes": truncated_by_bytes}


def format_read_output(display_path: str, outcome: dict[str, Any]) -> str:
    """Format one read outcome as the model-facing envelope.

    :param display_path: path rendered in the ``<path>`` element.
    :param outcome: the windowed read.
    :returns: the numbered lines plus a continuation or end-of-file footer.
    """
    lines = outcome.get("lines") or []
    offset = int(outcome.get("offset") or 1)
    total_lines = int(outcome.get("totalLines") or 0)
    end_line = lines[-1]["number"] if lines else max(0, offset - 1)
    if outcome.get("truncatedByBytes"):
        footer = f"(Output capped. Showing lines {offset}-{end_line}. Use offset={end_line + 1} to continue.)"
    elif end_line < total_lines:
        footer = f"(Showing lines {offset}-{end_line} of {total_lines}. Use offset={end_line + 1} to continue.)"
    else:
        footer = f"(End of file - total {total_lines} lines)"
    body = "\n".join(f"{line['number']}: {line['text']}" for line in lines)
    rendered = f"{body}\n\n{footer}" if lines else footer
    return f"<path>{display_path}</path>\n<type>file</type>\n<content>\n{rendered}\n</content>"


# ---------------------------------------------------------------------------
# edit / diff
# ---------------------------------------------------------------------------


def _diff_lines(text: str) -> list[str]:
    """Split one diff basis into lines the way a unified diff does.

    :param text: file text in any line-ending style.
    :returns: LF-normalized lines, without the phantom line a trailing newline implies.
    """
    normalized = text.replace("\r\n", "\n")
    lines = normalized.split("\n")
    if normalized.endswith("\n"):
        lines.pop()
    return lines


def compute_hunk_diffs(path: str, before: str, after: str) -> list[dict[str, Any]]:
    """Compute one diff per applied hunk with three context lines.

    :param path: path stamped on every produced diff.
    :param before: file text before the change.
    :param after: file text after the change.
    :returns: one ``{path, oldText, newText}`` entry per hunk; empty when identical.
    """
    before_lines = _diff_lines(before)
    after_lines = _diff_lines(after)
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines, autojunk=False)
    diffs: list[dict[str, Any]] = []
    for group in matcher.get_grouped_opcodes(DIFF_CONTEXT):
        old_lines: list[str] = []
        new_lines: list[str] = []
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                old_lines.extend(before_lines[i1:i2])
                new_lines.extend(after_lines[j1:j2])
                continue
            old_lines.extend(before_lines[i1:i2])
            new_lines.extend(after_lines[j1:j2])
        diffs.append(
            {
                "path": path,
                "oldText": "\n".join(old_lines) if old_lines else None,
                "newText": "\n".join(new_lines),
            }
        )
    return diffs


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate one glob pattern into a path regular expression.

    :param pattern: the model's glob pattern; ``/`` separates path segments.
    :returns: a compiled matcher anchored at both ends.
    """
    out: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern.startswith("**/", index):
                out.append("(?:.*/)?")
                index += 3
                continue
            if pattern.startswith("**", index):
                out.append(".*")
                index += 2
                continue
            out.append("[^/]*")
            index += 1
            continue
        if char == "?":
            out.append("[^/]")
            index += 1
            continue
        if char == "[":
            close = pattern.find("]", index + 1)
            if close != -1:
                out.append(pattern[index : close + 1])
                index = close + 1
                continue
        out.append(re.escape(char))
        index += 1
    return re.compile("^" + "".join(out) + "$", re.DOTALL)


def match_glob(pattern: str, relative_path: str) -> bool:
    """Whether one root-relative path matches a glob pattern.

    :param pattern: the model's glob pattern.
    :param relative_path: path relative to the search root, ``/``-separated.
    :returns: ``True`` when the pattern matches under the declared semantics.
    """
    if "/" not in pattern:
        return bool(_glob_to_regex(pattern).match(relative_path.rsplit("/", 1)[-1]))
    return bool(_glob_to_regex(pattern).match(relative_path))


def iter_files(
    root: Path, *, include_hidden: bool = True, allowed: Callable[[Path], bool] | None = None,
) -> Iterator[tuple[Path, str]]:
    """Walk one root, yielding files and their root-relative paths.

    :param root: directory to walk.
    :param include_hidden: whether names starting with ``.`` are kept at all.
    :yields: ``(absolute path, relative posix path)`` for every regular file.
    """
    for current, directories, files in os.walk(root):
        base = Path(current)
        directories[:] = sorted(
            name
            for name in directories
            if name not in VCS_EXCLUDES and (include_hidden or not name.startswith("."))
            and (allowed is None or allowed(base / name))
        )
        for name in sorted(files):
            if not include_hidden and name.startswith("."):
                continue
            path = base / name
            if (allowed is not None and not allowed(path)) or not path.is_file():
                continue
            yield path, path.relative_to(root).as_posix()


def _is_binary(path: Path) -> bool:
    """Whether one file looks binary.

    :param path: file to sniff.
    :returns: ``True`` when the first block contains a NUL byte.
    """
    try:
        with path.open("rb") as handle:
            return b"\x00" in handle.read(_BINARY_SNIFF_BYTES)
    except OSError:
        return True


def _preview(line: str, max_bytes: int) -> str:
    """Bound one matched line, preserving UTF-8 boundaries.

    :param line: the matched line without its newline.
    :param max_bytes: retained byte budget.
    :returns: the previewed line.
    """
    encoded = line.encode("utf-8")
    if len(encoded) <= max_bytes:
        return line
    return encoded[:max_bytes].decode("utf-8", "ignore")


def search_files(
    root: Path,
    pattern: str,
    *,
    include: str | None = None,
    max_matches: int = GREP_MAX_MATCHES,
    max_line_bytes: int = GREP_MAX_LINE_BYTES,
    allowed: Callable[[Path], bool] | None = None,
) -> list[dict[str, Any]]:
    """Search file contents with a Python regular expression.

    :param root: file or directory to search.
    :param pattern: the regular expression to match.
    :param include: one glob filter applied to root-relative paths.
    :param max_matches: maximum matches retained inline.
    :param max_line_bytes: retained byte budget per matched line.
    :returns: ``{path, lineNumber, line}`` matches in walk order.
    :raises FsError: ``SEARCH_FAILED`` for an invalid regular expression.
    """
    try:
        matcher = re.compile(pattern)
    except re.error as error:
        raise FsError(f"grep pattern is not a valid regular expression: {error}", "SEARCH_FAILED") from error

    candidates: Iterable[tuple[Path, str]]
    if root.is_file():
        candidates = [(root, root.name)]
    else:
        candidates = iter_files(root, allowed=allowed)

    matches: list[dict[str, Any]] = []
    for path, relative in candidates:
        if include and not match_glob(include, relative):
            continue
        if _is_binary(path):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for number, line in enumerate(text.split("\n"), start=1):
            if not matcher.search(line):
                continue
            matches.append(
                {
                    "path": relative,
                    "lineNumber": number,
                    "line": _preview(line[:-1] if line.endswith("\r") else line, max_line_bytes),
                }
            )
            if len(matches) >= max_matches:
                return matches
    return matches
