"""Workspace file tree browsing, bounded reading, and live change feed.

Counterpart of ``packages/api/workspace-files``:
- Strictly confines every tree walk and file read inside the workspace root;
  traversal attempts or escaping symlinks raise ``HarnessError("FS_SANDBOX_DENIED")``.
- Skips heavy generated/VCS directories during tree walks and sorts entries
  directories-first, alphabetically.
- Supports bounded UTF-8 text reads as well as base64 ``dataUrl`` responses for
  image assets so the frontend DocumentPreview renders code, Markdown, HTML,
  and images uniformly.
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from dsh.contracts import HarnessError

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_SKIP_DIRS",
    "WorkspaceFileService",
]

logger = logging.getLogger("dsh.workspace.files")

DEFAULT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "dist",
        ".pytest_cache",
    }
)
"""Heavy directories omitted from recursive workspace tree walks."""

DEFAULT_MAX_DEPTH = 3
DEFAULT_MAX_ENTRIES = 500
DEFAULT_MAX_BYTES = 262_144
_MAX_CHANGE_HISTORY = 200

_LANGUAGE_BY_EXT: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "jsx",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".vue": "vue",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".scss": "scss",
    ".less": "less",
    ".json": "json",
    ".jsonl": "json",
    ".md": "markdown",
    ".markdown": "markdown",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".toml": "toml",
    ".xml": "xml",
    ".svg": "svg",
    ".sql": "sql",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".ps1": "powershell",
    ".bat": "bat",
    ".cmd": "bat",
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".kt": "kotlin",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
    ".dockerfile": "dockerfile",
    ".txt": "plaintext",
    ".ini": "ini",
    ".cfg": "ini",
    ".env": "dotenv",
}

_EXTRA_MIME_BY_EXT: dict[str, str] = {
    ".ts": "text/typescript",
    ".tsx": "text/tsx",
    ".vue": "text/x-vue",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".yml": "application/yaml",
    ".yaml": "application/yaml",
    ".toml": "application/toml",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
}

_RASTER_IMAGE_EXTS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".avif"}
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _is_within(root: Path, target: Path) -> bool:
    root_text = _norm(root)
    target_text = _norm(target)
    if target_text == root_text:
        return True
    prefix = root_text if root_text.endswith(os.sep) else root_text + os.sep
    return target_text.startswith(prefix)


def _resolve_root(root: str | Path) -> Path:
    candidate = Path(root).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise HarnessError(
            f'cannot access workspace root "{root}": {error}',
            "FS_NOT_FOUND",
            cause=error,
        ) from error
    if not resolved.is_dir():
        raise HarnessError(f'workspace root "{resolved}" is not a directory', "FS_NOT_DIRECTORY")
    return resolved


def _resolve_confined(root: Path, rel_path: str, *, allow_root: bool = False) -> Path:
    """Resolve ``rel_path`` strictly inside ``root``.

    Rejects path traversal (``..`` escaping root), absolute paths outside ``root``,
    and symlinks resolving outside ``root`` with ``FS_SANDBOX_DENIED``.
    """
    cleaned = rel_path.strip() if isinstance(rel_path, str) else ""
    if not cleaned or cleaned in (".", "./"):
        if allow_root:
            return root
        raise HarnessError("path must be a non-empty relative path", "INVALID_REQUEST")

    # Reject NUL bytes immediately.
    if "\x00" in cleaned:
        raise HarnessError("path contains invalid NUL byte", "FS_SANDBOX_DENIED")

    candidate = Path(cleaned).expanduser()
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (root / candidate).resolve()

    if not _is_within(root, resolved):
        raise HarnessError(
            f'path "{rel_path}" resolves outside the workspace root',
            "FS_SANDBOX_DENIED",
        )
    return resolved


def _detect_language(path: Path) -> str:
    name_lower = path.name.lower()
    if name_lower == "dockerfile":
        return "dockerfile"
    if name_lower == "makefile":
        return "makefile"
    return _LANGUAGE_BY_EXT.get(path.suffix.lower(), "plaintext")


def _detect_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _EXTRA_MIME_BY_EXT:
        return _EXTRA_MIME_BY_EXT[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "text/plain"


def _looks_binary(sample: bytes) -> bool:
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    try:
        sample.decode("utf-8")
        return False
    except UnicodeDecodeError:
        # Allow a single clipped multi-byte UTF-8 sequence at the tail of the sample.
        if len(sample) > 4:
            try:
                sample[:-4].decode("utf-8")
                return False
            except UnicodeDecodeError:
                pass
        return True


class WorkspaceFileService:
    """Workspace file explorer, bounded reader, and per-session file-change feed."""

    def __init__(self, *, skip_dirs: frozenset[str] = DEFAULT_SKIP_DIRS) -> None:
        self._skip_dirs = skip_dirs
        self._lock = threading.RLock()
        self._subscribers: dict[str, list[Callable[[dict[str, Any]], Any]]] = {}
        self._changes: dict[str, deque[dict[str, Any]]] = {}

    def list_tree(
        self,
        root: str | Path,
        rel_path: str = "",
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> dict[str, Any]:
        """List workspace files and directories as a nested tree.

        Skips heavy directories (``.git``, ``node_modules``, ``__pycache__``,
        ``.venv``, ``dist``, ``.pytest_cache``), sorts directories before files
        alphabetically, and confines all traversal strictly inside ``root``.

        :param root: workspace root directory.
        :param rel_path: optional subdirectory relative to ``root``.
        :param max_depth: maximum nesting depth (1 = immediate children).
        :param max_entries: maximum total entries collected across the tree.
        :returns: ``{"root", "path", "entries", "totalEntries", "truncated"}``.
        :raises HarnessError: ``FS_SANDBOX_DENIED``, ``FS_NOT_FOUND``, or ``FS_NOT_DIRECTORY``.
        """
        resolved_root = _resolve_root(root)
        start_dir = _resolve_confined(resolved_root, rel_path, allow_root=True)
        if not start_dir.exists():
            raise HarnessError(f'directory "{rel_path}" does not exist', "FS_NOT_FOUND")
        if not start_dir.is_dir():
            raise HarnessError(f'path "{rel_path}" is not a directory', "FS_NOT_DIRECTORY")

        depth_limit = max(1, int(max_depth))
        entry_limit = max(1, int(max_entries))
        count = 0
        truncated = False

        def walk(current: Path, depth: int) -> list[dict[str, Any]]:
            nonlocal count, truncated
            raw_entries: list[tuple[bool, str, os.DirEntry[str], Path]] = []
            try:
                with os.scandir(current) as iterator:
                    for item in iterator:
                        name = item.name
                        try:
                            is_dir = item.is_dir(follow_symlinks=True)
                        except OSError:
                            continue
                        if is_dir and name in self._skip_dirs:
                            continue
                        try:
                            resolved_item = Path(item.path).resolve(strict=True)
                        except OSError:
                            continue
                        # Never follow symlinks that escape the workspace root.
                        if not _is_within(resolved_root, resolved_item):
                            continue
                        raw_entries.append((is_dir, name, item, resolved_item))
            except OSError:
                return []

            raw_entries.sort(key=lambda row: (not row[0], row[1].lower(), row[1]))

            nodes: list[dict[str, Any]] = []
            for is_dir, name, item, resolved_item in raw_entries:
                if count >= entry_limit:
                    truncated = True
                    break
                count += 1
                item_path = Path(item.path)
                try:
                    rel_posix = item_path.relative_to(resolved_root).as_posix()
                except ValueError:
                    rel_posix = resolved_item.relative_to(resolved_root).as_posix()
                if is_dir:
                    children = walk(item_path, depth + 1) if depth < depth_limit else []
                    nodes.append(
                        {
                            "name": name,
                            "path": rel_posix,
                            "isDir": True,
                            "children": children,
                        }
                    )
                else:
                    try:
                        size_bytes = item.stat(follow_symlinks=True).st_size
                    except OSError:
                        size_bytes = 0
                    nodes.append(
                        {
                            "name": name,
                            "path": rel_posix,
                            "isDir": False,
                            "sizeBytes": size_bytes,
                            "language": _detect_language(item_path),
                        }
                    )
            return nodes

        entries = walk(start_dir, 1)
        rel_start = "" if start_dir == resolved_root else start_dir.relative_to(resolved_root).as_posix()
        return {
            "root": str(resolved_root),
            "path": rel_start,
            "entries": entries,
            "totalEntries": count,
            "truncated": truncated,
        }

    def read_file(
        self,
        root: str | Path,
        rel_path: str,
        offset: int = 1,
        limit: int = 500,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> dict[str, Any]:
        """Read one confined workspace file with line-window and byte bounds.

        Supports UTF-8 text files (returning numbered ``lines`` and joined ``content``)
        and image assets (returning a base64 ``dataUrl`` when within ``max_bytes``).

        :param root: workspace root directory.
        :param rel_path: path to read, relative to ``root``.
        :param offset: 1-based starting line number for text reads.
        :param limit: maximum lines returned for text reads.
        :param max_bytes: byte budget for reading file content.
        :returns: structured file payload for the preview pane.
        :raises HarnessError: ``FS_SANDBOX_DENIED``, ``FS_NOT_FOUND``, or ``FS_IS_DIRECTORY``.
        """
        resolved_root = _resolve_root(root)
        target = _resolve_confined(resolved_root, rel_path, allow_root=False)
        if not target.exists():
            raise HarnessError(f'file "{rel_path}" does not exist', "FS_NOT_FOUND")
        if target.is_dir():
            raise HarnessError(f'path "{rel_path}" is a directory', "FS_IS_DIRECTORY")

        rel_posix = target.relative_to(resolved_root).as_posix()
        size_bytes = target.stat().st_size
        language = _detect_language(target)
        mime_type = _detect_mime(target)
        ext = target.suffix.lower()
        byte_budget = max(1, int(max_bytes))

        if ext in _RASTER_IMAGE_EXTS:
            payload: dict[str, Any] = {
                "path": str(target),
                "relPath": rel_posix,
                "language": language,
                "sizeBytes": size_bytes,
                "binary": True,
                "mimeType": mime_type,
                "totalLines": 0,
                "offset": 1,
                "lines": [],
            }
            if size_bytes <= byte_budget:
                raw_bytes = target.read_bytes()
                encoded = base64.b64encode(raw_bytes).decode("ascii")
                payload["dataUrl"] = f"data:{mime_type};base64,{encoded}"
            return payload

        with target.open("rb") as handle:
            raw_bytes = handle.read(byte_budget)

        sample = raw_bytes[:8192]
        if _looks_binary(sample):
            return {
                "path": str(target),
                "relPath": rel_posix,
                "language": language,
                "sizeBytes": size_bytes,
                "binary": True,
                "mimeType": mime_type if mime_type != "text/plain" else "application/octet-stream",
                "totalLines": 0,
                "offset": 1,
                "lines": [],
            }

        text = raw_bytes.decode("utf-8", errors="replace")
        all_lines = text.splitlines()
        total_lines = len(all_lines)
        start_line = max(1, int(offset))
        line_limit = max(1, int(limit))
        sliced = all_lines[start_line - 1 : start_line - 1 + line_limit]
        line_entries = [
            {"line": start_line + idx, "text": line_text}
            for idx, line_text in enumerate(sliced)
        ]

        result: dict[str, Any] = {
            "path": str(target),
            "relPath": rel_posix,
            "language": language,
            "sizeBytes": size_bytes,
            "binary": False,
            "mimeType": mime_type,
            "totalLines": total_lines,
            "offset": start_line,
            "lines": line_entries,
            "content": "\n".join(sliced),
        }
        if ext == ".svg" and size_bytes <= byte_budget:
            encoded = base64.b64encode(raw_bytes).decode("ascii")
            result["dataUrl"] = f"data:image/svg+xml;base64,{encoded}"
        return result

    def record_change(self, session_id: str, path: str, kind: str) -> dict[str, Any]:
        """Record one agent-initiated file change and notify active subscribers.

        :param session_id: owning session identifier.
        :param path: affected workspace-relative or absolute file path.
        :param kind: change kind (e.g. ``"created"``, ``"modified"``, ``"deleted"``).
        :returns: the emitted change event record.
        """
        event = {
            "sessionId": session_id,
            "path": path,
            "kind": kind,
            "timestamp": _utc_now(),
        }
        with self._lock:
            history = self._changes.setdefault(session_id, deque(maxlen=_MAX_CHANGE_HISTORY))
            history.append(event)
            listeners = list(self._subscribers.get(session_id, ()))
        for callback in listeners:
            try:
                callback(event)
            except Exception:  # noqa: BLE001 - isolate subscriber defects from writers
                logger.exception("workspace file change subscriber failed for session %s", session_id)
        return event

    def list_changes(self, session_id: str) -> list[dict[str, Any]]:
        """Return recent recorded file changes for ``session_id``."""
        with self._lock:
            return list(self._changes.get(session_id, ()))

    def subscribe_changes(
        self,
        session_id: str,
        cb: Callable[[dict[str, Any]], Any],
    ) -> Callable[[], None]:
        """Subscribe to live file-change events for ``session_id``.

        :param session_id: target session identifier.
        :param cb: listener invoked with each change dict.
        :returns: an idempotent unsubscribe callable.
        """
        with self._lock:
            listeners = self._subscribers.setdefault(session_id, [])
            listeners.append(cb)

        active = True

        def unsubscribe() -> None:
            nonlocal active
            if not active:
                return
            active = False
            with self._lock:
                current = self._subscribers.get(session_id)
                if current is not None:
                    try:
                        current.remove(cb)
                    except ValueError:
                        pass
                    if not current:
                        self._subscribers.pop(session_id, None)

        return unsubscribe
