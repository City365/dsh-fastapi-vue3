"""Multi-file patch parser, hunk matcher, and ``apply_patch`` tool.

1:1 port of ``packages/fs/fs-patch/src/{parse,apply}.ts`` and
``packages/fs/tool-fs/src/apply-patch*.ts``:

* Parses Codex-style patches wrapped in ``*** Begin Patch`` / ``*** End Patch``
  with ``*** Add File:``, ``*** Update File:``, ``*** Move to:``,
  ``*** Delete File:``, ``@@`` / ``@@ <context>`` hunks, and ``*** End of File``.
* Enforces workspace confinement on every path via
  :func:`dsh.tools.paths.resolve_path`.
* Validates every operation in memory before touching disk and rolls back on
  any I/O error so a rejected patch changes nothing.
* Returns structured ``meta = {"card": "diff", "diffs": [...], "files": [...]}``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..contracts.errors import HarnessError
from ..contracts.messages import TextBlock
from ..contracts.tools import (
    DiffCallView,
    FileDiff,
    FileLocation,
    ToolDefinition,
    ToolResult,
    ToolRunContext,
)
from ..sandbox.escalation import (
    escalation_schema_fields,
    map_fs_sandbox_error,
    resolve_tool_sandbox_policy,
)
from ..sandbox.roots import check_writable_target
from .errors import FsError, ToolArgsError
from .fs_support import compute_hunk_diffs
from .fsio import atomic_write_text
from .paths import display_path, resolve_local_path

__all__ = [
    "ApplyHunksFailure",
    "ApplyHunksResult",
    "ApplyPatchTool",
    "PatchHunk",
    "PatchOperation",
    "PatchParseError",
    "apply_hunks",
    "parse_patch",
]

_BEGIN = "*** Begin Patch"
_END = "*** End Patch"
_EOF = "*** End of File"
_MOVE = "*** Move to: "
_ADD = "*** Add File: "
_DELETE = "*** Delete File: "
_UPDATE = "*** Update File: "

_DASH_RE = re.compile(r"[\u2010-\u2015\u2212]")
_SQUOTE_RE = re.compile(r"[\u2018-\u201B]")
_DQUOTE_RE = re.compile(r"[\u201C-\u201F]")
_SPACE_RE = re.compile(r"[\u00A0\u2002-\u200A\u202F\u205F\u3000]")


class PatchParseError(HarnessError):
    """Syntax failure with a 1-based line number in the original patch text."""

    def __init__(self, line_number: int, reason: str) -> None:
        self.line_number = line_number
        self.reason = reason
        super().__init__(f"Invalid patch at line {line_number}: {reason}", "PATCH_SYNTAX")


@dataclass
class PatchHunk:
    """One contiguous replacement hunk inside an update operation."""

    line_number: int
    old_lines: list[str] = field(default_factory=list)
    new_lines: list[str] = field(default_factory=list)
    context: str | None = None
    is_end_of_file: bool = False


@dataclass
class PatchOperation:
    """One parsed file-level patch operation."""

    kind: Literal["add", "delete", "update"]
    path: str
    line_number: int
    content: str = ""
    move_to: str | None = None
    hunks: list[PatchHunk] = field(default_factory=list)


@dataclass(frozen=True)
class ApplyHunksFailure:
    """Diagnostic for the first hunk that failed to match file content."""

    hunk_line_number: int
    stage: Literal["context", "oldLines"]
    search_start: int
    pattern: list[str]


@dataclass(frozen=True)
class ApplyHunksResult:
    """Outcome of applying parsed hunks to LF-normalized file text."""

    ok: bool
    after: str | None = None
    failure: ApplyHunksFailure | None = None


@dataclass(frozen=True)
class _InputLine:
    text: str
    number: int


def _patch_lines(patch: str) -> list[_InputLine]:
    stripped_leading = patch.lstrip()
    leading = patch[: len(patch) - len(stripped_leading)]
    offset = leading.count("\n")
    trimmed = patch.strip()
    raw_lines = re.split(r"\r?\n", trimmed)
    lines = [_InputLine(text=text, number=offset + idx + 1) for idx, text in enumerate(raw_lines)]
    if not lines:
        raise PatchParseError(1, f"Expected '{_BEGIN}'")
    if (
        lines[0].text in ("<<EOF", "<<'EOF'", '<<"EOF"')
        and lines[-1].text.endswith("EOF")
        and len(lines) >= 4
    ):
        lines = lines[1:-1]
    if lines[0].text.strip() != _BEGIN:
        raise PatchParseError(lines[0].number, f"Expected '{_BEGIN}'")
    if lines[-1].text.strip() != _END:
        raise PatchParseError(lines[-1].number, f"Expected '{_END}'")
    return [
        _InputLine(text=line.text[:-1] if line.text.endswith("\r") else line.text, number=line.number)
        if idx < len(lines) - 1
        else line
        for idx, line in enumerate(lines)
    ]


def _empty_hunk(hunk: PatchHunk) -> bool:
    return not hunk.old_lines and not hunk.new_lines


def _ensure_update(operation: PatchOperation | None, line_number: int) -> None:
    if operation is None or operation.kind != "update":
        return
    if not operation.hunks:
        raise PatchParseError(
            operation.line_number, f"Update for '{operation.path}' requires at least one hunk"
        )
    if _empty_hunk(operation.hunks[-1]):
        raise PatchParseError(line_number, "Update hunk must contain context, added, or removed lines")


def _read_update(operation: PatchOperation, line: _InputLine) -> None:
    text = line.text.rstrip()
    previous = operation.hunks[-1] if operation.hunks else None
    marker = text == "@@" or text.startswith("@@ ")
    if previous is not None and previous.is_end_of_file:
        if text == "":
            return
        if not marker:
            raise PatchParseError(line.number, "Expected '@@' after '*** End of File'")
    if previous is None and operation.move_to is None and text.startswith(_MOVE):
        operation.move_to = text[len(_MOVE) :]
        return
    if marker:
        if previous is not None and _empty_hunk(previous):
            raise PatchParseError(
                line.number, "Update hunk must contain context, added, or removed lines"
            )
        hunk = PatchHunk(line_number=line.number, context=text[3:] if text.startswith("@@ ") else None)
        operation.hunks.append(hunk)
        return
    if text == _EOF:
        if previous is not None:
            if _empty_hunk(previous):
                raise PatchParseError(
                    line.number, "Update hunk must contain context, added, or removed lines"
                )
            previous.is_end_of_file = True
        return
    prefix = line.text[0] if line.text else ""
    if line.text != "" and prefix not in (" ", "+", "-"):
        raise PatchParseError(
            line.number, "Expected a context (' '), added ('+'), removed ('-') line, or '@@'"
        )
    if previous is None:
        hunk = PatchHunk(line_number=line.number)
        operation.hunks.append(hunk)
    else:
        hunk = previous
    content = line.text[1:] if line.text else ""
    if prefix == "+":
        hunk.new_lines.append(content)
    elif prefix == "-":
        hunk.old_lines.append(content)
    else:
        hunk.old_lines.append(content)
        hunk.new_lines.append(content)


def parse_patch(patch: str) -> list[PatchOperation]:
    """Parse a Codex-style multi-file patch without reading or modifying files.

    :param patch: raw patch text, optionally wrapped in an ``EOF`` heredoc.
    :returns: ordered list of :class:`PatchOperation` entries.
    :raises PatchParseError: on malformed patch syntax.
    """
    lines = _patch_lines(patch)
    operations: list[PatchOperation] = []
    ended = False
    last_line = lines[-1]
    for line in lines[1:]:
        operation = operations[-1] if operations else None
        header = (
            line.text.rstrip()
            if (operation is not None and operation.kind == "update" and line is not last_line)
            else line.text.strip()
        )
        if ended and line is not last_line:
            if line.text.strip() != "":
                raise PatchParseError(line.number, f"Unexpected content after '{_END}'")
            continue
        if header == _END:
            _ensure_update(operation, line.number)
            ended = True
        elif header.startswith(_ADD):
            _ensure_update(operation, line.number)
            operations.append(
                PatchOperation(kind="add", path=header[len(_ADD) :], line_number=line.number, content="")
            )
        elif header.startswith(_DELETE):
            _ensure_update(operation, line.number)
            operations.append(
                PatchOperation(kind="delete", path=header[len(_DELETE) :], line_number=line.number)
            )
        elif header.startswith(_UPDATE):
            _ensure_update(operation, line.number)
            operations.append(
                PatchOperation(kind="update", path=header[len(_UPDATE) :], line_number=line.number)
            )
        elif not operations and header.startswith("*** Environment ID:"):
            raise PatchParseError(
                line.number,
                "Environment ID headers are unsupported; the caller selects the filesystem provider",
            )
        elif operation is not None and operation.kind == "add" and line.text.startswith("+"):
            operation.content += f"{line.text[1:]}\n"
        elif operation is not None and operation.kind == "update":
            _read_update(operation, line)
        else:
            raise PatchParseError(
                line.number,
                "Expected an Add File, Delete File, or Update File header; added content must start with +",
            )
    return operations


def _normalize_punctuation(value: str) -> str:
    text = value.strip()
    text = _DASH_RE.sub("-", text)
    text = _SQUOTE_RE.sub("'", text)
    text = _DQUOTE_RE.sub('"', text)
    return _SPACE_RE.sub(" ", text)


_MATCH_PASSES: tuple[Callable[[str], str], ...] = (
    lambda v: v,
    lambda v: v.rstrip(),
    lambda v: v.strip(),
    _normalize_punctuation,
)


def _seek_sequence(
    lines: Sequence[str],
    pattern: Sequence[str],
    start: int,
    eof: bool,
) -> int | None:
    if not pattern:
        return start
    if len(pattern) > len(lines):
        return None
    last = len(lines) - len(pattern)
    first = last if eof else start
    for normalize in _MATCH_PASSES:
        expected = [normalize(item) for item in pattern]
        for idx in range(first, last + 1):
            if all(normalize(lines[idx + off]) == expected[off] for off in range(len(expected))):
                return idx
    return None


def apply_hunks(before: str, hunks: Sequence[PatchHunk]) -> ApplyHunksResult:
    """Apply parsed hunks to LF-normalized text without mutating inputs or disk.

    :param before: LF-normalized file text before patching.
    :param hunks: ordered :class:`PatchHunk` entries.
    :returns: :class:`ApplyHunksResult` with ``after`` text or the first failure.
    """
    original = before.split("\n")
    if original and original[-1] == "":
        original.pop()
    replacements: list[tuple[int, int, list[str]]] = []
    line_index = 0

    for hunk in hunks:
        if hunk.context is not None:
            ctx_pattern = [hunk.context]
            found = _seek_sequence(original, ctx_pattern, line_index, False)
            if found is None:
                return ApplyHunksResult(
                    ok=False,
                    failure=ApplyHunksFailure(
                        hunk_line_number=hunk.line_number,
                        stage="context",
                        search_start=line_index,
                        pattern=ctx_pattern,
                    ),
                )
            line_index = found + 1
        if not hunk.old_lines:
            start = len(original) - 1 if (original and original[-1] == "") else len(original)
            replacements.append((start, 0, list(hunk.new_lines)))
            continue

        pattern = list(hunk.old_lines)
        new_lines = list(hunk.new_lines)
        found = _seek_sequence(original, pattern, line_index, hunk.is_end_of_file)
        if found is None and pattern and pattern[-1] == "":
            pattern = pattern[:-1]
            if new_lines and new_lines[-1] == "":
                new_lines = new_lines[:-1]
            found = _seek_sequence(original, pattern, line_index, hunk.is_end_of_file)
        if found is None:
            return ApplyHunksResult(
                ok=False,
                failure=ApplyHunksFailure(
                    hunk_line_number=hunk.line_number,
                    stage="oldLines",
                    search_start=line_index,
                    pattern=list(hunk.old_lines),
                ),
            )
        replacements.append((found, len(pattern), new_lines))
        line_index = found + len(pattern)

    replacements.sort(key=lambda item: item[0])
    lines = list(original)
    for start, old_len, new_lines in reversed(replacements):
        lines = lines[:start] + new_lines + lines[start + old_len :]
    if not lines or lines[-1] != "":
        lines.append("")
    return ApplyHunksResult(ok=True, after="\n".join(lines))


def _detect_line_endings(raw: str) -> str:
    sample = raw[:4096]
    crlf = sample.count("\r\n")
    lf = sample.count("\n") - crlf
    return "CRLF" if crlf > lf else "LF"


@dataclass
class _PlannedWrite:
    path: Path
    display: str
    kind: Literal["add", "update", "delete", "move"]
    destination: str | None
    before: str | None
    after: str | None
    line_endings: str = "LF"
    delete_path: Path | None = None


class ApplyPatchTool(ToolDefinition):
    """Create, update, delete, or move UTF-8 text files atomically with one patch."""

    result_card = "diff"
    name = "apply_patch"
    description = (
        "Create, update, delete, or move UTF-8 text files with one patch; "
        "prefer it over multiple edit calls when a change spans several files or separated regions."
    )
    parameters = {
        "type": "object",
        "properties": {
            "input": {
                "type": "string",
                "required": True,
                "description": (
                    "Patch text: start with *** Begin Patch and end with *** End Patch. "
                    "Use *** Add File: path with + lines; *** Update File: path, optionally followed by *** Move to: path, "
                    "with @@ or @@ context and space-prefixed context, + added, or - removed lines; "
                    "*** End of File anchors the last hunk to the file end. Use *** Delete File: path to delete. "
                    "Paths are relative to the Session working directory."
                ),
            },
            **escalation_schema_fields("operation"),
        },
        "additionalProperties": False,
    }

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        """Parse, preflight-check, and atomically apply one multi-file patch.

        :param args: validated arguments carrying ``input`` (patch text).
        :param exec_ctx: execution identity and workspace ``cwd``.
        :returns: canonical commit summary with per-file changes and diffs.
        :raises ToolArgsError: when ``input`` is missing or not a string.
        :raises PatchParseError: on invalid patch syntax.
        :raises FsError: on workspace escape, missing/conflicting file,
            unmatched hunk, or I/O failure (with rollback).
        """
        raw_input = args.get("input") if isinstance(args, dict) else None
        if raw_input is None and isinstance(args, dict):
            raw_input = args.get("patch")
        if not isinstance(raw_input, str) or raw_input.strip() == "":
            raise ToolArgsError(["input must be a non-empty string"])

        operations = parse_patch(raw_input)
        if not operations:
            return {"operations": [], "files": [], "affectedPaths": [], "changes": []}

        sandbox_policy = await resolve_tool_sandbox_policy(
            "apply_patch",
            args if isinstance(args, dict) else {},
            exec_ctx,
            subject="operation",
        )

        # Phase 1: Preflight every operation against an in-memory overlay so
        # any validation or hunk-match failure aborts with zero disk mutations.
        virtual_files: dict[Path, str | None] = {}
        line_ending_map: dict[Path, str] = {}
        planned: list[_PlannedWrite] = []
        affected_paths: list[str] = []

        def _read_virtual(path: Path, shown: str) -> str | None:
            if path in virtual_files:
                return virtual_files[path]
            if not path.exists():
                return None
            if path.is_dir():
                raise FsError(f'cannot patch "{shown}": not a regular file', "FS_NOT_REGULAR_FILE")
            try:
                with path.open("r", encoding="utf-8", newline="") as handle:
                    raw_text = handle.read()
            except UnicodeDecodeError as error:
                raise FsError(f'cannot patch "{shown}": not UTF-8 text', "FS_NOT_TEXT", cause=error) from error
            except OSError as error:
                raise FsError(f'cannot patch "{shown}": {error}', "FS_IO_ERROR", cause=error) from error
            line_ending_map[path] = _detect_line_endings(raw_text)
            normalized = raw_text.replace("\r\n", "\n")
            virtual_files[path] = normalized
            return normalized

        for op in operations:
            src_path = resolve_local_path(exec_ctx.cwd, op.path, label="path")
            src_display = display_path(exec_ctx.cwd, src_path)
            try:
                src_path = check_writable_target(src_path, src_display, sandbox_policy)
            except Exception as error:
                raise map_fs_sandbox_error(error, sandbox_policy) from error

            if op.kind == "add":
                existing = _read_virtual(src_path, src_display)
                if existing is not None:
                    raise FsError(
                        f'cannot add "{src_display}" (patch line {op.line_number}): file already exists',
                        "FS_ALREADY_EXISTS",
                    )
                virtual_files[src_path] = op.content
                line_ending_map[src_path] = "LF"
                planned.append(
                    _PlannedWrite(
                        path=src_path,
                        display=src_display,
                        kind="add",
                        destination=None,
                        before=None,
                        after=op.content,
                        line_endings="LF",
                    )
                )
                affected_paths.append(src_display)

            elif op.kind == "delete":
                existing = _read_virtual(src_path, src_display)
                if existing is None:
                    raise FsError(
                        f'cannot delete "{src_display}" (patch line {op.line_number}): file not found',
                        "FS_NOT_FOUND",
                    )
                virtual_files[src_path] = None
                planned.append(
                    _PlannedWrite(
                        path=src_path,
                        display=src_display,
                        kind="delete",
                        destination=None,
                        before=existing,
                        after=None,
                        delete_path=src_path,
                    )
                )
                affected_paths.append(src_display)

            elif op.kind == "update":
                existing = _read_virtual(src_path, src_display)
                if existing is None:
                    raise FsError(
                        f'cannot update "{src_display}" (patch line {op.line_number}): file not found',
                        "FS_NOT_FOUND",
                    )
                applied = apply_hunks(existing, op.hunks)
                if not applied.ok or applied.after is None:
                    failure = applied.failure
                    hunk_line = failure.hunk_line_number if failure is not None else op.line_number
                    stage = failure.stage if failure is not None else "oldLines"
                    raise FsError(
                        f'cannot update "{src_display}" (patch line {hunk_line}): failed to match hunk ({stage})',
                        "FS_EDIT_NOT_FOUND",
                    )
                endings = line_ending_map.get(src_path, "LF")
                if op.move_to is not None:
                    dst_path = resolve_local_path(exec_ctx.cwd, op.move_to, label="move_to")
                    dst_display = display_path(exec_ctx.cwd, dst_path)
                    try:
                        dst_path = check_writable_target(dst_path, dst_display, sandbox_policy)
                    except Exception as error:
                        raise map_fs_sandbox_error(error, sandbox_policy) from error
                    if dst_path != src_path:
                        dst_existing = _read_virtual(dst_path, dst_display)
                        if dst_existing is not None:
                            raise FsError(
                                f'cannot move "{src_display}" to "{dst_display}" (patch line {op.line_number}): destination already exists',
                                "FS_ALREADY_EXISTS",
                            )
                    virtual_files[src_path] = None
                    virtual_files[dst_path] = applied.after
                    line_ending_map[dst_path] = endings
                    planned.append(
                        _PlannedWrite(
                            path=dst_path,
                            display=src_display,
                            kind="move",
                            destination=dst_display,
                            before=existing,
                            after=applied.after,
                            line_endings=endings,
                            delete_path=src_path if dst_path != src_path else None,
                        )
                    )
                    affected_paths.append(dst_display)
                else:
                    virtual_files[src_path] = applied.after
                    planned.append(
                        _PlannedWrite(
                            path=src_path,
                            display=src_display,
                            kind="update",
                            destination=None,
                            before=existing,
                            after=applied.after,
                            line_endings=endings,
                        )
                    )
                    affected_paths.append(src_display)

        # Phase 2: Snapshot affected disk paths and commit atomically with rollback.
        touched_disk: set[Path] = set()
        for item in planned:
            touched_disk.add(item.path)
            if item.delete_path is not None:
                touched_disk.add(item.delete_path)

        originals: dict[Path, bytes | None] = {}
        for disk_path in touched_disk:
            originals[disk_path] = disk_path.read_bytes() if disk_path.is_file() else None

        try:
            for item in planned:
                if item.kind == "delete":
                    if item.delete_path is not None and item.delete_path.exists():
                        item.delete_path.unlink()
                else:
                    assert item.after is not None
                    rendered_text = (
                        item.after.replace("\n", "\r\n") if item.line_endings == "CRLF" else item.after
                    )
                    atomic_write_text(
                        item.path,
                        rendered_text,
                        display_path=item.destination or item.display,
                        signal=exec_ctx.signal,
                        existing_destination=item.path.exists(),
                    )
                    if item.delete_path is not None and item.delete_path != item.path and item.delete_path.exists():
                        item.delete_path.unlink()
        except (OSError, FsError) as error:
            # Roll back every touched path to its pre-commit snapshot.
            for disk_path, raw_bytes in originals.items():
                try:
                    if raw_bytes is None:
                        disk_path.unlink(missing_ok=True)
                    else:
                        disk_path.parent.mkdir(parents=True, exist_ok=True)
                        disk_path.write_bytes(raw_bytes)
                except OSError:
                    continue
            if isinstance(error, FsError) and error.code == "FS_ABORTED":
                raise
            raise FsError(f"apply_patch commit failed and was rolled back: {error}", "FS_IO_ERROR", cause=error) from error

        # Phase 3: Build canonical output records.
        op_records: list[dict[str, Any]] = []
        file_records: list[dict[str, Any]] = []
        change_records: list[dict[str, Any]] = []
        for idx, item in enumerate(planned):
            target_display = item.destination or item.display
            entry: dict[str, Any] = {
                "index": idx,
                "kind": item.kind,
                "path": item.display,
                "status": "completed",
            }
            if item.destination is not None:
                entry["destination"] = item.destination
            op_records.append(entry)
            file_entry: dict[str, Any] = {"path": target_display, "kind": item.kind}
            if item.destination is not None:
                file_entry["from"] = item.display
            file_records.append(file_entry)
            change_records.append(
                {
                    "path": target_display,
                    "before": item.before,
                    "after": item.after,
                }
            )

        return {
            "operations": op_records,
            "files": file_records,
            "affectedPaths": list(dict.fromkeys(affected_paths)),
            "changes": change_records,
        }

    def render(self, args: Any, value: Any) -> list[Any]:
        """Render the concise model-facing summary matching ``renderPatch``."""
        operations = list(value.get("operations") or [])
        if not operations:
            return [TextBlock(text="Success. No operations in patch.")]
        lines: list[str] = ["Success. Updated the following files:"]
        for bucket in ("add", "update", "delete"):
            for op in operations:
                normalized = "update" if op.get("kind") == "move" else op.get("kind")
                if normalized != bucket:
                    continue
                marker = "A" if bucket == "add" else ("D" if bucket == "delete" else "M")
                target = op.get("destination") or op.get("path")
                lines.append(f"{marker} {target}")
        return [TextBlock(text="\n".join(lines))]

    def presentation_meta(self, args: Any, value: Any) -> Any:
        """Project replayable diff metadata ``{"card": "diff", "diffs": [...], "files": [...]}``."""
        diffs: list[dict[str, Any]] = []
        for change in value.get("changes") or []:
            path = str(change.get("path") or "")
            before = change.get("before")
            after = change.get("after")
            if before is None and after is not None:
                diffs.append({"path": path, "oldText": None, "newText": str(after)})
            elif after is None and before is not None:
                diffs.append({"path": path, "oldText": str(before), "newText": ""})
            elif before is not None and after is not None:
                diffs.extend(compute_hunk_diffs(path, str(before), str(after)))
        return {
            "card": "diff",
            "diffs": diffs,
            "files": list(value.get("files") or []),
        }

    def present_call(self, args: Any) -> DiffCallView | None:
        """Preview pending patch operations as a diff card."""
        raw_input = args.get("input") if isinstance(args, dict) else None
        if not isinstance(raw_input, str):
            return None
        try:
            operations = parse_patch(raw_input)
        except PatchParseError:
            return None
        diffs: list[FileDiff] = []
        paths: list[str] = []
        for op in operations:
            if op.path not in paths:
                paths.append(op.path)
            if op.move_to and op.move_to not in paths:
                paths.append(op.move_to)
            if op.kind == "add":
                diffs.append(FileDiff(path=op.path, oldText=None, newText=op.content))
            elif op.kind == "update":
                old_text = "\n".join(line for h in op.hunks for line in h.old_lines) or None
                new_text = "\n".join(line for h in op.hunks for line in h.new_lines)
                diffs.append(FileDiff(path=op.path, oldText=old_text, newText=new_text))
        label = "file" if len(paths) == 1 else "files"
        return DiffCallView(
            title=f"Apply patch ({len(paths)} {label})",
            diffs=diffs,
            locations=[FileLocation(path=p) for p in paths],
        )

    def present_result(self, args: Any, result: ToolResult) -> DiffCallView | None:
        """Present completed patch diffs from durable metadata."""
        if result.isError:
            return None
        meta = result.meta if isinstance(result.meta, dict) else None
        diffs = meta.get("diffs") if meta else None
        if not isinstance(diffs, list):
            return None
        return DiffCallView(
            title="Apply patch",
            diffs=[FileDiff(**entry) for entry in diffs if isinstance(entry, dict)],
        )
