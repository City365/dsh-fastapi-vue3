"""Model-facing filesystem tools: ``read``, ``write``, ``edit``, ``glob``, ``grep``.

Counterpart of ``packages/fs/tool-fs`` and ``packages/fs/tool-fs-search``:
schemas, argument validation, read windows, diff presentation, and the model-facing
text envelopes are 1:1; the provider behind them is the local filesystem walking
the session workspace.

Deviation: the path argument is named ``path`` per
``docs/02-BACKEND-INTERFACES.md`` §4 (the TypeScript tools call it ``file_path``);
``file_path`` is still accepted so a TypeScript-written session replays. There is
no version-guarded mutation, no ``apply_patch``/``read_image``, no sandbox
escalation, and no formatted-result spill file.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..contracts.errors import ToolOutputError
from ..contracts.messages import TextBlock
from ..contracts.tools import (
    DiffCallView,
    FileDiff,
    FileLocation,
    GenericCallView,
    ReadResultView,
    SearchResultView,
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
from .fsio import atomic_write_text
from .fs_support import (
    GLOB_MAX_RESULTS,
    GREP_MAX_LINE_BYTES,
    GREP_MAX_MATCHES,
    READ_LIMIT,
    READ_MAX_BYTES,
    READ_MAX_LINE_LENGTH,
    compute_hunk_diffs,
    format_read_output,
    iter_files,
    match_glob,
    read_window,
    search_files,
)
from .paths import display_path, resolve_local_path, resolve_tool_read_path
from .schema import validate_json_schema

__all__ = ["EditTool", "GlobTool", "GrepTool", "ReadTool", "WriteTool", "LANG_BY_SUFFIX"]

LANG_BY_SUFFIX = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".json": "json",
    ".md": "markdown",
    ".css": "css",
    ".html": "html",
    ".vue": "vue",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".toml": "toml",
    ".sh": "bash",
    ".ps1": "powershell",
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".sql": "sql",
}
"""Syntax-highlighting hint per file suffix, for the read card."""


def _lang_for(path: str) -> str | None:
    """Derive the read card's language hint from a path.

    :param path: the model-facing path.
    :returns: the language id, or ``None`` for an unknown suffix.
    """
    suffix = os.path.splitext(path)[1].lower()
    return LANG_BY_SUFFIX.get(suffix)


def _path_argument(args: Any, *, tool: str = "") -> str:
    """Read the model's path argument, accepting the TypeScript name.

    :param args: parsed arguments.
    :param tool: tool name used in the failure diagnostic.
    :returns: the supplied path text.
    :raises ToolArgsError: when no path was supplied.
    """
    raw = args.get("path")
    if raw is None:
        raw = args.get("file_path")
    if not isinstance(raw, str) or raw.strip() == "":
        raise ToolArgsError(["path must be a non-empty string"])
    return raw


def _read_text(path: Path, display: str) -> str:
    """Read one UTF-8 text file.

    :param path: absolute file path.
    :param display: path used in diagnostics.
    :returns: the decoded text with line endings preserved.
    :raises FsError: ``FS_NOT_FOUND``/``FS_NOT_REGULAR_FILE``/``FS_IO_ERROR``.
    """
    if not path.exists():
        raise FsError(f'cannot read "{display}": not found', "FS_NOT_FOUND")
    if path.is_dir():
        raise FsError(f'cannot read "{display}": not a regular file', "FS_NOT_REGULAR_FILE")
    try:
        # newline="" keeps CRLF intact so an edit can restore the file's own style.
        with path.open("r", encoding="utf-8", newline="") as handle:
            return handle.read()
    except UnicodeDecodeError as error:
        raise FsError(f'cannot read "{display}": not UTF-8 text', "FS_NOT_TEXT", cause=error) from error
    except OSError as error:
        raise FsError(f'cannot read "{display}": {error}', "FS_IO_ERROR", cause=error) from error


def _detect_line_endings(raw: str) -> str:
    """Detect the dominant line-ending style of one file.

    :param raw: the raw file text.
    :returns: ``"CRLF"`` or ``"LF"``.
    """
    sample = raw[:4096]
    crlf = sample.count("\r\n")
    lf = sample.count("\n") - crlf
    return "CRLF" if crlf > lf else "LF"


class ReadTool(ToolDefinition):
    """Read a UTF-8 text file and return line-numbered content."""

    result_card = "read"
    name = "read"
    description = "Read a UTF-8 text file and return line-numbered content."
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "required": True, "description": "Path to read, resolved against the session workspace."},
            "offset": {"type": "number", "description": "1-based first line to return. Defaults to 1."},
            "limit": {"type": "number", "description": f"Maximum number of lines to return. Defaults to {READ_LIMIT}."},
        },
        "additionalProperties": False,
    }

    def __init__(self, *, limit: int = READ_LIMIT, max_line_length: int = READ_MAX_LINE_LENGTH, max_bytes: int = READ_MAX_BYTES) -> None:
        """Build one read tool.

        :param limit: default and maximum lines returned by one call.
        :param max_line_length: maximum characters kept per line.
        :param max_bytes: maximum bytes returned for the selected lines.
        """
        self._limit = limit
        self._max_line_length = max_line_length
        self._max_bytes = max_bytes

    def _parse(self, args: Any) -> tuple[str, int, int]:
        """Validate the call's arguments.

        :param args: parsed arguments.
        :returns: ``(path, offset, limit)``.
        :raises ToolArgsError: for a non-positive offset or an over-large limit.
        """
        raw = _path_argument(args)
        violations: list[str] = []
        offset = args.get("offset")
        limit = args.get("limit")
        if offset is not None and (not isinstance(offset, int) or isinstance(offset, bool) or offset < 1):
            violations.append("offset must be a positive integer")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
            violations.append("limit must be a positive integer")
        if isinstance(limit, int) and not isinstance(limit, bool) and limit > self._limit:
            violations.append(f"limit must be less than or equal to {self._limit}")
        if violations:
            raise ToolArgsError(violations)
        return raw, int(offset) if offset is not None else 1, int(limit) if limit is not None else self._limit

    def is_concurrency_safe(self, args: Any) -> bool:
        """Reader-only calls may run beside sibling calls.

        :param args: parsed arguments.
        :returns: always ``True``.
        """
        return True

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        """Read one windowed slice of a text file.

        :param args: validated arguments.
        :param exec_ctx: execution identity and cancellation.
        :returns: ``{path, offset, lines, totalLines}``.
        """
        raw, offset, limit = self._parse(args)
        path = resolve_tool_read_path(exec_ctx, raw)
        shown = display_path(exec_ctx.cwd, path)
        text = _read_text(path, shown)
        window = read_window(
            text,
            offset=offset,
            limit=limit,
            max_line_length=self._max_line_length,
            max_bytes=self._max_bytes,
            display_path=shown,
        )
        return {"path": shown, "offset": offset, "lines": window["lines"], "totalLines": window["totalLines"]}

    def render(self, args: Any, value: Any) -> list[Any]:
        """Render the numbered window for the model.

        :param args: parsed arguments.
        :param value: the canonical read value.
        :returns: one text block with the read envelope.
        """
        _, _, limit = self._parse(args)
        lines = value.get("lines") or []
        end_line = lines[-1]["number"] if lines else max(0, int(value.get("offset") or 1) - 1)
        truncated_by_bytes = len(lines) < limit and end_line < int(value.get("totalLines") or 0)
        return [
            TextBlock(
                text=format_read_output(
                    str(value.get("path") or ""),
                    {
                        "offset": int(value.get("offset") or 1),
                        "lines": lines,
                        "totalLines": int(value.get("totalLines") or 0),
                        **({"truncatedByBytes": True} if truncated_by_bytes else {}),
                    },
                )
            )
        ]

    def presentation_meta(self, args: Any, value: Any) -> Any:
        """Project the replayable read card payload.

        The wire carries only this ``meta``, so it carries the card
        discriminator a front end switches on.

        :param args: parsed arguments.
        :param value: the canonical read value.
        :returns: the card tag, the structured window, and its language hint.
        """
        path = str(value.get("path") or "")
        lang = _lang_for(path)
        return {
            "card": "read",
            "path": path,
            "offset": int(value.get("offset") or 1),
            "lines": list(value.get("lines") or []),
            "totalLines": int(value.get("totalLines") or 0),
            **({"lang": lang} if lang else {}),
        }

    def validate_output(self, args: Any, value: Any) -> None:
        """Enforce the declared read output contract.

        :param args: parsed arguments.
        :param value: the canonical read value.
        :raises ToolOutputError: when the value does not satisfy the declaration.
        """
        violations = validate_json_schema(_read_schema(), value)
        if violations:
            raise ToolOutputError(self.name, violations)

    def present_call(self, args: Any) -> GenericCallView:
        """Present the pending call as a titled generic card.

        :param args: parsed arguments.
        :returns: the generic card intent with a follow-along location.
        """
        raw = str(args.get("path") or args.get("file_path") or "")
        offset = args.get("offset")
        limit = args.get("limit")
        start = offset if isinstance(offset, int) else 1
        if isinstance(limit, int) and limit > 0:
            window = f" ({start} - {start + limit - 1})"
        elif offset is not None:
            window = f" (from line {offset})"
        else:
            window = ""
        return GenericCallView(
            title=f"Read {raw}{window}",
            kind="read",
            locations=[FileLocation(path=raw, line=start)],
        )

    def present_result(self, args: Any, result: ToolResult) -> ReadResultView | None:
        """Present the completed read as a line-numbered card.

        :param args: parsed arguments.
        :param result: the durable result projection.
        :returns: the read card, or ``None`` for the generic fallback.
        """
        if result.isError:
            return None
        meta = result.meta if isinstance(result.meta, dict) else None
        if meta is None:
            return None
        body = result.content[0].text if len(result.content) == 1 and result.content[0].type == "text" else None
        if body is None:
            return None
        return ReadResultView(
            path=str(meta.get("path") or ""),
            lines=list(meta.get("lines") or []),
            offset=meta.get("offset"),
            totalLines=meta.get("totalLines"),
            lang=meta.get("lang"),
            content=[TextBlock(text=body)],
        )


class WriteTool(ToolDefinition):
    """Create or fully replace a UTF-8 text file."""

    result_card = "diff"
    name = "write"
    description = "Create or fully replace a UTF-8 text file."
    parameters = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "required": True,
                "description": "Path to write, resolved against the session workspace. Provide `path` before `content`.",
            },
            "content": {"type": "string", "required": True, "description": "Full UTF-8 text content to write."},
            **escalation_schema_fields("operation"),
        },
        "additionalProperties": False,
    }

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        """Write one file, creating missing parent directories.

        :param args: validated ``path``/``content`` arguments.
        :param exec_ctx: execution identity and cancellation.
        :returns: ``{path, operation, before, after}``.
        """
        raw = _path_argument(args)
        content = args.get("content")
        if not isinstance(content, str):
            raise ToolArgsError(["content must be a string"])
        sandbox_policy = await resolve_tool_sandbox_policy("write", args, exec_ctx, subject="operation")
        path = resolve_local_path(exec_ctx.cwd, raw)
        shown = display_path(exec_ctx.cwd, path)
        try:
            path = check_writable_target(path, shown, sandbox_policy)
        except Exception as error:
            raise map_fs_sandbox_error(error, sandbox_policy) from error
        before: str | None = None
        operation = "create"
        if path.exists():
            if path.is_dir():
                raise FsError(f'cannot write "{shown}": not a regular file', "FS_NOT_REGULAR_FILE")
            before = _read_text(path, shown)
            operation = "update"
        atomic_write_text(
            path,
            content,
            display_path=shown,
            signal=exec_ctx.signal,
            existing_destination=(operation == "update"),
        )
        return {"path": shown, "operation": operation, "before": before, "after": content}

    def render(self, args: Any, value: Any) -> list[Any]:
        """Render the write confirmation envelope.

        :param args: parsed arguments.
        :param value: the canonical write value.
        :returns: one text block; file content is never echoed back.
        """
        verb = "Created" if value.get("operation") == "create" else "Updated"
        return [TextBlock(text=f"<path>{value.get('path')}</path>\n<type>file</type>\n<content>\n{verb} file\n</content>")]

    def presentation_meta(self, args: Any, value: Any) -> Any:
        """Project the applied diff hunks for the write card.

        :param args: parsed arguments.
        :param value: the canonical write value.
        :returns: the card tag, the diff payload, and the operation.
        """
        before = value.get("before")
        diffs = (
            []
            if before is None
            else compute_hunk_diffs(str(value.get("path") or ""), str(before), str(value.get("after") or ""))
        )
        return {"card": "diff", "operation": value.get("operation"), "path": value.get("path"), "diffs": diffs}

    def validate_output(self, args: Any, value: Any) -> None:
        """Enforce the declared write output contract.

        :param args: parsed arguments.
        :param value: the canonical write value.
        :raises ToolOutputError: when the value does not satisfy the declaration.
        """
        violations = validate_json_schema(_write_schema(), value)
        if violations:
            raise ToolOutputError(self.name, violations)

    def present_call(self, args: Any) -> DiffCallView:
        """Present the pending call as a diff card.

        :param args: parsed arguments.
        :returns: the diff card intent.
        """
        raw = str(args.get("path") or args.get("file_path") or "")
        return DiffCallView(
            title=f"Write {raw}",
            diffs=[FileDiff(path=raw, oldText=None, newText=str(args.get("content") or ""))],
            locations=[FileLocation(path=raw)],
        )

    def present_result(self, args: Any, result: ToolResult) -> DiffCallView | None:
        """Present the completed write as a diff card.

        :param args: parsed arguments.
        :param result: the durable result projection.
        :returns: the diff card, or ``None`` for the generic fallback.
        """
        if result.isError:
            return None
        raw = str(args.get("path") or args.get("file_path") or "")
        meta = result.meta if isinstance(result.meta, dict) else {}
        diffs = meta.get("diffs")
        if not isinstance(diffs, list) or not diffs:
            diffs = [{"path": str(meta.get("path") or raw), "oldText": None, "newText": str(args.get("content") or "")}]
        return DiffCallView(title=f"Write {raw}", diffs=[FileDiff(**entry) for entry in diffs])


class EditTool(ToolDefinition):
    """Edit an existing UTF-8 text file by replacing literal text."""

    result_card = "diff"
    name = "edit"
    description = "Edit an existing UTF-8 text file by replacing literal text."
    parameters = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "required": True,
                "description": "Path to edit, resolved against the session workspace. Provide `path` before `old_string` and `new_string`.",
            },
            "old_string": {"type": "string", "required": True, "description": "Literal text to replace."},
            "new_string": {
                "type": "string",
                "required": True,
                "description": "Literal replacement text. Use an empty string to delete the match.",
            },
            "replace_all": {
                "type": "boolean",
                "description": "Replace all matches. Defaults to false; when false, old_string must appear exactly once.",
            },
            **escalation_schema_fields("operation"),
        },
        "additionalProperties": False,
    }

    def _parse(self, args: Any) -> tuple[str, str, str, bool]:
        """Validate the call's arguments.

        :param args: parsed arguments.
        :returns: ``(path, old_string, new_string, replace_all)``.
        :raises ToolArgsError: for a blank path, an empty ``old_string``, or an equal pair.
        """
        raw = _path_argument(args)
        old = args.get("old_string")
        new = args.get("new_string")
        violations: list[str] = []
        if not isinstance(old, str) or old == "":
            violations.append("old_string must be a non-empty string")
        if not isinstance(new, str):
            violations.append("new_string must be a string")
        if isinstance(old, str) and isinstance(new, str) and old == new:
            violations.append("old_string and new_string must differ")
        if violations:
            raise ToolArgsError(violations)
        replace_all = bool(args.get("replace_all") or False)
        return raw, str(old), str(new), replace_all

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        """Apply one literal replacement.

        :param args: validated arguments.
        :param exec_ctx: execution identity and cancellation.
        :returns: ``{path, before, after}``.
        :raises FsError: ``FS_EDIT_NOT_FOUND`` or ``FS_AMBIGUOUS_EDIT``.
        """
        raw, old, new, replace_all = self._parse(args)
        sandbox_policy = await resolve_tool_sandbox_policy("edit", args, exec_ctx, subject="operation")
        path = resolve_local_path(exec_ctx.cwd, raw)
        shown = display_path(exec_ctx.cwd, path)
        try:
            path = check_writable_target(path, shown, sandbox_policy)
        except Exception as error:
            raise map_fs_sandbox_error(error, sandbox_policy) from error
        raw_text = _read_text(path, shown)
        line_endings = _detect_line_endings(raw_text)
        content = raw_text.replace("\r\n", "\n")
        old_norm = old.replace("\r\n", "\n")
        new_norm = new.replace("\r\n", "\n")
        replacements = content.count(old_norm)
        if replacements == 0:
            raise FsError(f'old_string was not found in "{shown}"', "FS_EDIT_NOT_FOUND")
        if replacements > 1 and not replace_all:
            raise FsError(
                f'old_string appears {replacements} times in "{shown}"; pass replace_all to replace every match',
                "FS_AMBIGUOUS_EDIT",
            )
        updated = content.replace(old_norm, new_norm)
        written = updated.replace("\n", "\r\n") if line_endings == "CRLF" else updated
        atomic_write_text(
            path,
            written,
            display_path=shown,
            signal=exec_ctx.signal,
            existing_destination=True,
        )
        return {"path": shown, "before": content, "after": updated}

    def render(self, args: Any, value: Any) -> list[Any]:
        """Render the edit confirmation sentence.

        :param args: parsed arguments.
        :param value: the canonical edit value.
        :returns: one text block.
        """
        replace_all = bool(args.get("replace_all") or False)
        if replace_all:
            text = f"The file {value.get('path')} has been updated. All occurrences were successfully replaced."
        else:
            text = f"The file {value.get('path')} has been updated successfully."
        return [TextBlock(text=text)]

    def presentation_meta(self, args: Any, value: Any) -> Any:
        """Project the applied diff hunks for the edit card.

        :param args: parsed arguments.
        :param value: the canonical edit value.
        :returns: the card tag and the diff payload.
        """
        return {
            "card": "diff",
            "path": value.get("path"),
            "diffs": compute_hunk_diffs(
                str(value.get("path") or ""), str(value.get("before") or ""), str(value.get("after") or "")
            ),
        }

    def validate_output(self, args: Any, value: Any) -> None:
        """Enforce the declared edit output contract.

        :param args: parsed arguments.
        :param value: the canonical edit value.
        :raises ToolOutputError: when the value does not satisfy the declaration.
        """
        violations = validate_json_schema(_edit_schema(), value)
        if violations:
            raise ToolOutputError(self.name, violations)

    def present_call(self, args: Any) -> DiffCallView:
        """Present the pending call as a diff card.

        :param args: parsed arguments.
        :returns: the diff card intent of the literal replacement.
        """
        raw = str(args.get("path") or args.get("file_path") or "")
        old = str(args.get("old_string") or "")
        return DiffCallView(
            title=f"Edit {raw}",
            diffs=[FileDiff(path=raw, oldText=old or None, newText=str(args.get("new_string") or ""))],
            locations=[FileLocation(path=raw)],
        )

    def present_result(self, args: Any, result: ToolResult) -> DiffCallView | None:
        """Present the completed edit as a diff card.

        :param args: parsed arguments.
        :param result: the durable result projection.
        :returns: the diff card, or ``None`` for the generic fallback.
        """
        if result.isError:
            return None
        meta = result.meta if isinstance(result.meta, dict) else None
        diffs = meta.get("diffs") if meta else None
        if not isinstance(diffs, list) or not diffs:
            return None
        raw = str(args.get("path") or args.get("file_path") or "")
        return DiffCallView(title=f"Edit {raw}", diffs=[FileDiff(**entry) for entry in diffs])


class GlobTool(ToolDefinition):
    """Find files whose paths match a glob pattern."""

    result_card = "search"
    name = "glob"
    description = (
        "Find files, not directories, whose paths match a glob pattern, including hidden and ignored files. "
        f"Returns up to {GLOB_MAX_RESULTS} paths in modification-time order; a larger result keeps the first paths "
        "and reports where the complete list was saved."
    )
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "required": True,
                "description": (
                    'Glob pattern to match file paths against (e.g. "**/*.ts", "src/**/*.test.js"). '
                    'A pattern with no "/" matches the basename at any depth, so "*" and "*.ts" both search the '
                    "whole tree; include a separator to anchor the depth."
                ),
            },
            "path": {
                "type": "string",
                "description": "Directory to search in. Defaults to the session workspace; a relative path resolves against it.",
            },
        },
        "additionalProperties": False,
    }

    def __init__(self, *, max_results: int = GLOB_MAX_RESULTS) -> None:
        """Build one glob tool.

        :param max_results: maximum paths retained inline.
        """
        self._max_results = max_results

    def is_concurrency_safe(self, args: Any) -> bool:
        """Discovery records no file observation.

        :param args: parsed arguments.
        :returns: always ``True``.
        """
        return True

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        """Walk the workspace and collect matching file paths.

        :param args: validated ``pattern``/``path`` arguments.
        :param exec_ctx: execution identity and cancellation.
        :returns: ``{root, paths}`` in modification-time order.
        """
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or pattern.strip() == "":
            raise ToolArgsError(["pattern must be a non-empty string"])
        raw_root = args.get("path")
        if raw_root is not None and (not isinstance(raw_root, str) or raw_root.strip() == ""):
            raise ToolArgsError(["path must be a non-empty string when given"])
        root = resolve_tool_read_path(exec_ctx, raw_root if isinstance(raw_root, str) else ".")
        if not root.exists():
            raise FsError(f'cannot search "{raw_root}": not found', "FS_NOT_FOUND")
        if not root.is_dir():
            raise FsError(f'cannot search "{raw_root}": not a directory', "FS_NOT_DIRECTORY")

        entries: list[tuple[float, str]] = []
        access = getattr(exec_ctx.sandbox_policy, "directory_access", None)
        for path, relative in iter_files(root, allowed=access.allows if access else None):
            if not match_glob(pattern, relative):
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = 0.0
            entries.append((mtime, relative))
        entries.sort(key=lambda entry: (entry[0], entry[1]))
        root_label = raw_root if isinstance(raw_root, str) else "."
        return {"root": root_label, "paths": [entry[1] for entry in entries]}

    def render(self, args: Any, value: Any) -> list[Any]:
        """Render the discovered paths for the model.

        :param args: parsed arguments.
        :param value: the canonical glob value.
        :returns: one text block listing the paths.
        """
        paths = list(value.get("paths") or [])
        if not paths:
            return [TextBlock(text="No files found")]
        if len(paths) <= self._max_results:
            return [TextBlock(text="\n".join(paths))]
        shown = paths[: self._max_results]
        return [
            TextBlock(
                text="\n".join(shown)
                + f"\n\n(Showing {len(shown)} of {len(paths)} paths; narrow the pattern or path to see more.)"
            )
        ]

    def presentation_meta(self, args: Any, value: Any) -> Any:
        """Project the replayable search card payload.

        :param args: parsed arguments.
        :param value: the canonical glob value.
        :returns: the card tag, the paths payload, and its truncation signal.
        """
        paths = list(value.get("paths") or [])
        shown = paths[: self._max_results]
        return {
            "card": "search",
            "shape": "paths",
            "paths": shown,
            "truncated": len(paths) > self._max_results,
            "total": len(paths),
        }

    def validate_output(self, args: Any, value: Any) -> None:
        """Enforce the declared glob output contract.

        :param args: parsed arguments.
        :param value: the canonical glob value.
        :raises ToolOutputError: when the value does not satisfy the declaration.
        """
        violations = validate_json_schema(_glob_schema(), value)
        if violations:
            raise ToolOutputError(self.name, violations)

    def present_call(self, args: Any) -> GenericCallView:
        """Present the pending call as a search card.

        :param args: parsed arguments.
        :returns: the generic card intent with ``kind: 'search'``.
        """
        pattern = str(args.get("pattern") or "")
        where = f" in {args['path']}" if isinstance(args.get("path"), str) else ""
        return GenericCallView(title=f"Glob {pattern}{where}", kind="search", rawInput=pattern)

    def present_result(self, args: Any, result: ToolResult) -> SearchResultView | None:
        """Present the completed call as a search card.

        :param args: parsed arguments.
        :param result: the durable result projection.
        :returns: the search card, or ``None`` for the generic fallback.
        """
        if result.isError:
            return None
        meta = result.meta if isinstance(result.meta, dict) else None
        if not meta or meta.get("shape") != "paths":
            return None
        return SearchResultView(
            shape="paths",
            paths=list(meta.get("paths") or []),
            truncated=bool(meta.get("truncated")),
            total=int(meta.get("total") or 0),
        )


class GrepTool(ToolDefinition):
    """Search file contents with a regular expression."""

    result_card = "search"
    name = "grep"
    description = (
        "Search file contents with a regular expression. Returns matching lines with line numbers, grouped by file. "
        f"Returns up to {GREP_MAX_MATCHES} matches; a larger result reports where the complete match list was saved."
    )
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "required": True, "description": "Regular expression to search for."},
            "path": {
                "type": "string",
                "description": "File or directory to search. Defaults to the session workspace; a relative path resolves against it.",
            },
            "include": {
                "type": "string",
                "description": 'One glob filter for which files to search (e.g. "*.ts", "*.{js,jsx}"). Not a list; negation is not supported.',
            },
        },
        "additionalProperties": False,
    }

    def __init__(self, *, max_matches: int = GREP_MAX_MATCHES, max_line_bytes: int = GREP_MAX_LINE_BYTES) -> None:
        """Build one grep tool.

        :param max_matches: maximum matches retained inline.
        :param max_line_bytes: retained byte budget per matched line.
        """
        self._max_matches = max_matches
        self._max_line_bytes = max_line_bytes

    def is_concurrency_safe(self, args: Any) -> bool:
        """Search records no file observation.

        :param args: parsed arguments.
        :returns: always ``True``.
        """
        return True

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        """Search one file or directory for the pattern.

        :param args: validated ``pattern``/``path``/``include`` arguments.
        :param exec_ctx: execution identity and cancellation.
        :returns: ``{matches}`` grouped later by the renderer.
        """
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or pattern == "":
            raise ToolArgsError(["pattern must be a non-empty string"])
        raw_path = args.get("path")
        if raw_path is not None and (not isinstance(raw_path, str) or raw_path.strip() == ""):
            raise ToolArgsError(["path must be a non-empty string when given"])
        include = args.get("include")
        if include == "":
            include = None
        if include is not None and not isinstance(include, str):
            raise ToolArgsError(["include must be a string when given"])
        root = resolve_tool_read_path(exec_ctx, raw_path if isinstance(raw_path, str) else ".")
        if not root.exists():
            raise FsError(f'cannot search "{raw_path}": not found', "FS_NOT_FOUND")
        access = getattr(exec_ctx.sandbox_policy, "directory_access", None)
        matches = search_files(
            root,
            pattern,
            include=include,
            max_matches=self._max_matches,
            max_line_bytes=self._max_line_bytes,
            allowed=access.allows if access else None,
        )
        return {"matches": matches}

    def render(self, args: Any, value: Any) -> list[Any]:
        """Render the matches grouped by file.

        :param args: parsed arguments.
        :param value: the canonical grep value.
        :returns: one text block with the found-count header and grouped rows.
        """
        matches = list(value.get("matches") or [])
        if not matches:
            return [TextBlock(text="No matches found")]
        groups: dict[str, list[dict[str, Any]]] = {}
        for match in matches:
            groups.setdefault(str(match.get("path")), []).append(match)
        body = "\n\n".join(
            f"{path}\n" + "\n".join(f"Line {match['lineNumber']}: {match['line']}" for match in group)
            for path, group in groups.items()
        )
        noun = "match" if len(matches) == 1 else "matches"
        return [TextBlock(text=f"Found {len(matches)} {noun}\n\n{body}")]

    def presentation_meta(self, args: Any, value: Any) -> Any:
        """Project the replayable search card payload.

        :param args: parsed arguments.
        :param value: the canonical grep value.
        :returns: the card tag, the by-file groups, and the truncation signal.
        """
        matches = list(value.get("matches") or [])
        groups: dict[str, list[dict[str, Any]]] = {}
        for match in matches:
            groups.setdefault(str(match.get("path")), []).append(
                {"lineNumber": match.get("lineNumber"), "line": match.get("line")}
            )
        return {
            "card": "search",
            "shape": "matches",
            "files": [{"path": path, "matches": group} for path, group in groups.items()],
            "truncated": len(matches) >= self._max_matches,
            "total": len(matches),
        }

    def validate_output(self, args: Any, value: Any) -> None:
        """Enforce the declared grep output contract.

        :param args: parsed arguments.
        :param value: the canonical grep value.
        :raises ToolOutputError: when the value does not satisfy the declaration.
        """
        violations = validate_json_schema(_grep_schema(), value)
        if violations:
            raise ToolOutputError(self.name, violations)

    def present_call(self, args: Any) -> GenericCallView:
        """Present the pending call as a search card.

        :param args: parsed arguments.
        :returns: the generic card intent with ``kind: 'search'``.
        """
        pattern = str(args.get("pattern") or "")
        where = f" in {args['path']}" if isinstance(args.get("path"), str) else ""
        include = args.get("include")
        filter_text = f" ({include})" if isinstance(include, str) and include != "" else ""
        return GenericCallView(title=f"Grep {pattern}{where}{filter_text}", kind="search", rawInput=pattern)

    def present_result(self, args: Any, result: ToolResult) -> SearchResultView | None:
        """Present the completed call as a search card.

        :param args: parsed arguments.
        :param result: the durable result projection.
        :returns: the search card, or ``None`` for the generic fallback.
        """
        if result.isError:
            return None
        meta = result.meta if isinstance(result.meta, dict) else None
        if not meta or meta.get("shape") != "matches":
            return None
        return SearchResultView(
            shape="matches",
            files=list(meta.get("files") or []),
            truncated=bool(meta.get("truncated")),
            total=int(meta.get("total") or 0),
        )


# ---------------------------------------------------------------------------
# Output schemas
# ---------------------------------------------------------------------------


def _read_schema() -> dict[str, Any]:
    """The canonical ``read`` output schema.

    :returns: JSON schema of the read value.
    """
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["path", "offset", "lines", "totalLines"],
        "properties": {
            "path": {"type": "string"},
            "offset": {"type": "integer"},
            "lines": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["number", "text"],
                    "properties": {"number": {"type": "integer"}, "text": {"type": "string"}},
                },
            },
            "totalLines": {"type": "integer"},
        },
    }


def _write_schema() -> dict[str, Any]:
    """The canonical ``write`` output schema.

    :returns: JSON schema of the write value.
    """
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["path", "operation", "before", "after"],
        "properties": {
            "path": {"type": "string"},
            "operation": {"type": "string", "enum": ["create", "update"]},
            "before": {"type": ["string", "null"]},
            "after": {"type": "string"},
        },
    }


def _edit_schema() -> dict[str, Any]:
    """The canonical ``edit`` output schema.

    :returns: JSON schema of the edit value.
    """
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["path", "before", "after"],
        "properties": {"path": {"type": "string"}, "before": {"type": "string"}, "after": {"type": "string"}},
    }


def _glob_schema() -> dict[str, Any]:
    """The canonical ``glob`` output schema.

    :returns: JSON schema of the glob value.
    """
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["root", "paths"],
        "properties": {"root": {"type": "string"}, "paths": {"type": "array", "items": {"type": "string"}}},
    }


def _grep_schema() -> dict[str, Any]:
    """The canonical ``grep`` output schema.

    :returns: JSON schema of the grep value.
    """
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["matches"],
        "properties": {
            "matches": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["path", "lineNumber", "line"],
                    "properties": {
                        "path": {"type": "string"},
                        "lineNumber": {"type": "integer"},
                        "line": {"type": "string"},
                    },
                },
            }
        },
    }


TOOLS: list[ToolDefinition] = [ReadTool(), WriteTool(), EditTool(), GlobTool(), GrepTool()]
"""Module-level defaults registered by :data:`dsh.tools.TOOLS`."""


def create_tools() -> list[ToolDefinition]:
    """Build the five filesystem tools with default caps.

    :returns: read, write, edit, glob, and grep.
    """
    return [ReadTool(), WriteTool(), EditTool(), GlobTool(), GrepTool()]
