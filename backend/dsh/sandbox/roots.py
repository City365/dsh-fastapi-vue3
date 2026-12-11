"""Shared writable-root derivation and filesystem path containment.

1:1 Python port of ``packages/sandbox/sandbox/src/roots.ts`` and
``packages/fs/fs-sandbox/src/containment.ts``:

- ``workspace-write`` permits writes under the session workspace root,
  explicit additional writable directories, and platform temporary areas
  (``os.tmpdir()`` / ``/tmp``).
- ``read-only`` permits no writes (empty allow-list).
- ``danger-full-access`` delegates unfenced.
- Containment uses a lexical fast path plus ``os.stat`` ``(st_dev, st_ino)``
  ancestor identity fallback so Windows 8.3 short names and case variants
  resolve accurately without weakening containment.
"""

from __future__ import annotations

import errno
import os
import stat as stat_mod
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dsh.contracts.errors import HarnessError
from dsh.contracts.events import SandboxMode

__all__ = [
    "DirectoryAccess",
    "SandboxExecutionPolicy",
    "SandboxInvalidRootError",
    "canonical_path",
    "check_writable_target",
    "is_path_under",
    "workspace_writable_roots",
    "writable_roots",
]


class SandboxInvalidRootError(HarnessError):
    """A workspace root or explicit directory grant cannot be enforced safely."""

    def __init__(
        self,
        path: str,
        detail: str,
        subject: str = "additional writable directory",
    ) -> None:
        super().__init__(f'Invalid {subject} "{path}": {detail}', "SANDBOX_INVALID_ROOT")


@dataclass(frozen=True)
class DirectoryAccess:
    """Hard read/write limits for a scoped employee tool invocation."""

    employee: Path
    read_root: Path
    write_root: Path | None
    protected: tuple[Path, ...]

    def allows(self, target: Path, *, write: bool = False) -> bool:
        return self._resolve_allowed(target, write=write) is not None

    def _resolve_allowed(self, target: Path, *, write: bool) -> Path | None:
        try:
            resolved = target.resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        root = self.write_root if write else self.read_root
        if root is None or not resolved.is_relative_to(root):
            return None
        if any(resolved.is_relative_to(path) for path in self.protected):
            return None
        if resolved.is_relative_to(self.employee):
            if write and (resolved == self.employee / "AGENTS.md" or resolved.is_relative_to(self.employee / ".agents")):
                return None
        elif resolved.is_relative_to(self.employee.parent):
            return None
        return resolved

    def check(self, target: Path, *, write: bool = False) -> Path:
        from dsh.tools.errors import FsError

        resolved = self._resolve_allowed(target, write=write)
        if resolved is None:
            action = "write" if write else "read"
            raise FsError(f'employee directory policy denies {action} of "{target}"', "FS_SANDBOX_DENIED")
        return resolved


@dataclass(frozen=True)
class SandboxExecutionPolicy:
    """Complete per-call file sandbox policy stamped onto a tool invocation."""

    mode: SandboxMode
    workspace_root: str
    additional_writable_roots: tuple[str, ...] = ()
    session_id: str | None = None
    allowed_exact_paths: tuple[str, ...] = ()
    directory_access: DirectoryAccess | None = None


def canonical_path(path: str | Path) -> str:
    """Resolve a root to its canonical physical path, falling back to literal spelling."""
    text = str(path)
    try:
        return os.path.realpath(text, strict=True)
    except OSError:
        try:
            return os.path.realpath(text)
        except OSError:
            return text


def _additional_root(path: str) -> str:
    """Validate an explicit additional writable root: existing, physical, non-symlink directory."""
    try:
        physical = os.path.realpath(path, strict=True)
        info = os.stat(physical)
    except OSError as error:
        raise SandboxInvalidRootError(path, f"cannot read the directory: {error}") from error
    if not stat_mod.S_ISDIR(info.st_mode):
        raise SandboxInvalidRootError(path, "expected an existing directory")
    norm_given = os.path.normcase(os.path.normpath(path))
    norm_phys = os.path.normcase(os.path.normpath(physical))
    if norm_given != norm_phys:
        raise SandboxInvalidRootError(
            path,
            f'use the physical directory path "{physical}"; symlinked grants are not supported',
        )
    return physical


def workspace_writable_roots(policy: SandboxExecutionPolicy) -> list[str]:
    """Return canonical workspace-owned writable roots (workspace + explicit extras)."""
    if policy.mode != "workspace-write":
        return []
    additional = [_additional_root(entry) for entry in policy.additional_writable_roots]
    return list(dict.fromkeys([canonical_path(policy.workspace_root), *additional]))


def writable_roots(policy: SandboxExecutionPolicy) -> list[str]:
    """Return all canonical writable roots for ``policy`` (1:1 ``roots.ts``)."""
    if policy.mode != "workspace-write":
        return []
    roots = [
        *workspace_writable_roots(policy),
        canonical_path("/tmp"),
        canonical_path(tempfile.gettempdir()),
    ]
    return list(dict.fromkeys(roots))


def _comparable_path(path: str, case_sensitive: bool) -> str:
    normalized = os.path.normpath(path)
    return normalized if case_sensitive else normalized.lower()


def _is_lexically_under(path: str, root: str, case_sensitive: bool) -> bool:
    comp_target = _comparable_path(path, case_sensitive)
    comp_root = _comparable_path(root, case_sensitive)
    if comp_target == comp_root:
        return True
    prefix = comp_root if comp_root.endswith(os.sep) else comp_root + os.sep
    return comp_target.startswith(prefix)


def _stat_if_present(path: str) -> os.stat_result | None:
    try:
        return os.stat(path)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        from dsh.tools.errors import FsError

        raise FsError(f'cannot stat "{path}": {error}', "FS_IO_ERROR", cause=error) from error


def _same_identity(left: os.stat_result, right: os.stat_result) -> bool:
    return left.st_dev == right.st_dev and left.st_ino == right.st_ino and left.st_ino != 0


def is_path_under(
    path: str,
    root: str,
    *,
    case_sensitive: bool | None = None,
) -> bool:
    """Determine whether ``path`` equals ``root`` or lies beneath it.

    Mirrors ``packages/fs/fs-sandbox/src/containment.ts``: lexical check first,
    then walks existing ancestors comparing ``(st_dev, st_ino)`` against ``root``
    to recognize Windows 8.3 short-name aliases and case differences.
    """
    cs = (os.name != "nt") if case_sensitive is None else case_sensitive
    if _is_lexically_under(path, root, cs):
        return True

    root_info = _stat_if_present(root)
    if root_info is None:
        return False

    ancestor = path
    while True:
        ancestor_info = _stat_if_present(ancestor)
        if ancestor_info is not None and _same_identity(ancestor_info, root_info):
            return True
        parent = os.path.dirname(ancestor)
        if parent == ancestor:
            return False
        ancestor = parent


def _matches_exact_allowed(target_key: str, allowed_paths: tuple[str, ...]) -> bool:
    if not allowed_paths:
        return False
    case_sensitive = os.name != "nt"
    comp_target = _comparable_path(target_key, case_sensitive)
    for allowed in allowed_paths:
        if _comparable_path(canonical_path(allowed), case_sensitive) == comp_target:
            return True
    return False


def check_writable_target(
    target: Path,
    display: str,
    policy: SandboxExecutionPolicy,
) -> Path:
    """Enforce ``policy`` on a mutation target and return the re-canonicalized path.

    Mirrors ``SandboxedFileSystem.checkedTarget`` in ``packages/fs/fs-sandbox/src/index.ts``.
    """
    if policy.directory_access is not None:
        return policy.directory_access.check(target, write=True)
    if policy.mode == "danger-full-access":
        return target
    # Re-canonicalize immediately before checking to narrow ancestor-symlink TOCTOU.
    fresh = Path(os.path.realpath(str(target)))
    fresh_key = str(fresh)
    if _matches_exact_allowed(fresh_key, policy.allowed_exact_paths):
        return fresh
    if policy.mode == "read-only":
        from dsh.tools.errors import FsError

        raise FsError(
            f'cannot write "{display}": file access denied under read-only mode',
            "FS_SANDBOX_DENIED",
        )
    for root in writable_roots(policy):
        if is_path_under(fresh_key, root):
            return fresh
    from dsh.tools.errors import FsError

    raise FsError(
        f'cannot write "{display}": file access denied under workspace-write mode',
        "FS_SANDBOX_DENIED",
    )
