"""Path resolution and confinement for the filesystem and search tools.

Every model-supplied path resolves against the call's ``cwd`` and must stay
inside it, which is the port's equivalent of the TypeScript filesystem sandbox
(``packages/fs/tool-fs/src/sandbox.ts`` + ``ctx.fs`` confinement).

Deviation: the TypeScript backend enforces confinement in the ``ctx.fs`` provider
with per-call sandbox modes and escalation approvals. This port confines inside
``cwd`` only and reports a denial as ``FS_SANDBOX_DENIED``.
"""

from __future__ import annotations

import os
from pathlib import Path

from .errors import FsError

__all__ = ["display_path", "resolve_local_path", "resolve_path", "resolve_root"]


def resolve_local_path(cwd: str | None, raw: str, *, label: str = "path") -> Path:
    """Resolve one model path against ``cwd`` without workspace confinement.

    Mirrors ``LocalFileSystem.resolve`` in ``packages/fs/fs-local``: reads pass
    through untouched under every sandbox mode, while mutations enforce
    ``writable_roots`` via :func:`dsh.sandbox.roots.check_writable_target`.
    """
    if not isinstance(raw, str) or raw.strip() == "":
        raise FsError(f"{label} must be a non-empty string", "FS_NOT_FOUND")
    root = resolve_root(cwd)
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    return candidate.resolve()


def resolve_tool_read_path(exec_ctx: object, raw: str) -> Path:
    """Resolve a tool read target using the session's directory restriction, if any."""
    path = resolve_local_path(getattr(exec_ctx, "cwd", None), raw)
    policy = getattr(exec_ctx, "sandbox_policy", None)
    access = getattr(policy, "directory_access", None)
    return access.check(path) if access is not None else path


def _norm(path: str) -> str:
    """Normalize one absolute path for comparison.

    :param path: absolute path text.
    :returns: the platform-normalized form used for prefix checks.
    """
    return os.path.normcase(os.path.normpath(path))


def resolve_root(cwd: str | None) -> Path:
    """Resolve the workspace root one call may touch.

    :param cwd: the session working directory, or ``None``.
    :returns: the absolute existing root directory.
    :raises FsError: ``FS_NOT_FOUND`` when the root does not exist.
    """
    root = Path(cwd if cwd else os.getcwd()).expanduser()
    try:
        resolved = root.resolve(strict=True)
    except OSError as error:
        raise FsError(f'cannot access workspace root "{root}": {error}', "FS_NOT_FOUND", cause=error) from error
    if not resolved.is_dir():
        raise FsError(f'workspace root "{resolved}" is not a directory', "FS_NOT_DIRECTORY")
    return resolved


def resolve_path(
    cwd: str | None,
    raw: str,
    *,
    label: str = "path",
    allow_outside: bool = False,
) -> Path:
    """Resolve one model path inside the workspace root (or anywhere when explicitly authorized).

    :param cwd: the session working directory; ``None`` uses the process directory.
    :param raw: the model-supplied path; relative paths resolve against ``cwd``.
    :param label: argument name used in failure diagnostics.
    :param allow_outside: when ``True`` (granted by ``danger-full-access``, plan-file
        policy, or explicit user approval), allow paths outside ``cwd``.
    :returns: the absolute resolved path (not required to exist).
    :raises FsError: ``FS_SANDBOX_DENIED`` when the path escapes the root without authorization.
    """
    if not isinstance(raw, str) or raw.strip() == "":
        raise FsError(f"{label} must be a non-empty string", "FS_NOT_FOUND")
    root = resolve_root(cwd)
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    # resolve() without strict walks existing symlinks; a missing tail stays literal.
    resolved = candidate.resolve()
    if not allow_outside:
        root_text = _norm(str(root))
        resolved_text = _norm(str(resolved))
        if resolved_text != root_text and not resolved_text.startswith(root_text + os.sep):
            raise FsError(
                f'{label} "{raw}" resolves outside the workspace root "{root}"',
                "FS_SANDBOX_DENIED",
            )
    return resolved


def display_path(cwd: str | None, path: Path) -> str:
    """Render one path relative to the workspace root for the model.

    :param cwd: the session working directory.
    :param path: the absolute path to render.
    :returns: a root-relative path with forward slashes, or the absolute path.
    """
    try:
        root = resolve_root(cwd)
    except FsError:
        return str(path)
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)
