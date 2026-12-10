"""Workspace store, host directory picker browse backend, and open-in-app launcher.

Counterparts of:
- ``packages/workspace/workspace`` (:class:`WorkspaceRecord`, :class:`WorkspaceStore`)
- ``packages/host/directory-picker-browse`` (:func:`browse_directory`)
- ``packages/host/open-in-app`` (:func:`detect_open_in_apps`, :func:`open_path_in_app`)
"""

from __future__ import annotations

import logging
import os
import shutil
import string
import subprocess
import sys
import tempfile
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import json

from dsh.contracts import HarnessError

__all__ = [
    "WORKSPACES_FILENAME",
    "WorkspaceRecord",
    "WorkspaceStore",
    "browse_directory",
    "detect_open_in_apps",
    "open_path_in_app",
]

logger = logging.getLogger("dsh.workspace")

WORKSPACES_FILENAME = "workspaces.json"
"""Persisted workspace catalog under ``<home>/storages/workspaces.json``."""


def _utc_now() -> str:
    """Return an ISO-8601 UTC timestamp with a ``Z`` suffix."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_key(path: Path) -> str:
    """Return a platform-normalized canonical key for workspace deduplication."""
    return os.path.normcase(os.path.normpath(str(path)))


def _atomic_write_json(target: Path, payload: Any) -> None:
    """Write JSON atomically via a same-directory temporary file and ``os.replace``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".workspaces-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclass
class WorkspaceRecord:
    """One persisted workspace entry.

    :param id: stable generated workspace identifier.
    :param name: display label; defaults to the final path segment or root spelling.
    :param rootPath: canonical resolved directory path.
    :param createdAt: ISO-8601 UTC creation timestamp.
    :param lastOpenedAt: ISO-8601 UTC timestamp of the latest open/create/touch.
    :param archived: whether the workspace is hidden from active lists.
    :param pinned: whether the workspace is pinned near the top of the switcher.
    """

    id: str
    name: str
    rootPath: str
    createdAt: str
    lastOpenedAt: str
    archived: bool = False
    pinned: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize into the wire/storage camelCase mapping."""
        return {
            "id": self.id,
            "name": self.name,
            "rootPath": self.rootPath,
            "createdAt": self.createdAt,
            "lastOpenedAt": self.lastOpenedAt,
            "archived": self.archived,
            "pinned": self.pinned,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> WorkspaceRecord | None:
        """Parse one persisted record, returning ``None`` for malformed entries."""
        if not isinstance(raw, dict):
            return None
        record_id = raw.get("id")
        name = raw.get("name")
        root_path = raw.get("rootPath")
        created_at = raw.get("createdAt")
        last_opened_at = raw.get("lastOpenedAt")
        if not (
            isinstance(record_id, str)
            and record_id
            and isinstance(name, str)
            and name
            and isinstance(root_path, str)
            and root_path
        ):
            return None
        now = _utc_now()
        return cls(
            id=record_id,
            name=name,
            rootPath=root_path,
            createdAt=created_at if isinstance(created_at, str) and created_at else now,
            lastOpenedAt=last_opened_at if isinstance(last_opened_at, str) and last_opened_at else now,
            archived=bool(raw.get("archived", False)),
            pinned=bool(raw.get("pinned", False)),
        )


class WorkspaceStore:
    """Durable workspace registry persisted atomically to ``<home>/storages/workspaces.json``."""

    def __init__(self, home: Path | str) -> None:
        self._home = Path(home)
        self._path = self._home / "storages" / WORKSPACES_FILENAME
        self._lock = threading.RLock()
        self._records: dict[str, WorkspaceRecord] = {}
        self._load()

    @property
    def storage_path(self) -> Path:
        """Absolute path to ``workspaces.json``."""
        return self._path

    def _load(self) -> None:
        if not self._path.is_file():
            self._records = {}
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            logger.warning("ignoring unreadable workspace catalog %s: %s", self._path, error)
            self._records = {}
            return
        items = raw.get("workspaces") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            self._records = {}
            return
        loaded: dict[str, WorkspaceRecord] = {}
        for item in items:
            record = WorkspaceRecord.from_dict(item)
            if record is not None:
                loaded[record.id] = record
        self._records = loaded

    def _save(self) -> None:
        payload = {
            "version": 1,
            "workspaces": [record.to_dict() for record in self._ordered_records()],
        }
        _atomic_write_json(self._path, payload)

    def _ordered_records(self) -> list[WorkspaceRecord]:
        return sorted(
            self._records.values(),
            key=lambda rec: (not rec.pinned, rec.archived, rec.lastOpenedAt),
            reverse=False,
        )

    def list(self, *, include_archived: bool = True) -> list[WorkspaceRecord]:
        """Return workspaces ordered with pinned first, then most recently opened.

        :param include_archived: when ``False``, omit archived workspaces.
        :returns: copy of matching workspace records.
        """
        with self._lock:
            records = list(self._records.values())
            if not include_archived:
                records = [rec for rec in records if not rec.archived]
            records.sort(key=lambda rec: rec.lastOpenedAt, reverse=True)
            records.sort(key=lambda rec: (not rec.pinned, rec.archived))
            return [WorkspaceRecord(**rec.to_dict()) for rec in records]

    def get(self, workspace_id: str) -> WorkspaceRecord:
        """Fetch one workspace by id.

        :param workspace_id: target workspace id.
        :returns: the matching workspace record.
        :raises HarnessError: ``WORKSPACE_NOT_FOUND`` when no record matches.
        """
        with self._lock:
            record = self._records.get(workspace_id)
            if record is None:
                raise HarnessError(
                    f'workspace "{workspace_id}" not found',
                    "WORKSPACE_NOT_FOUND",
                    details={"workspaceId": workspace_id},
                )
            return WorkspaceRecord(**record.to_dict())

    def create(self, root_path: str, name: str | None = None) -> WorkspaceRecord:
        """Create or deduplicate a workspace for an existing directory.

        Validates that ``root_path`` resolves to an existing directory. If a workspace
        with the same canonical path already exists, updates its ``lastOpenedAt`` (and
        optional non-empty ``name``) and returns it instead of creating a duplicate.

        :param root_path: filesystem directory path.
        :param name: optional display name; defaults to the directory basename.
        :returns: the created or existing workspace record.
        :raises HarnessError: ``INVALID_WORKSPACE_PATH`` / ``FS_NOT_FOUND`` / ``FS_NOT_DIRECTORY``.
        """
        if not isinstance(root_path, str) or not root_path.strip():
            raise HarnessError("workspace rootPath must be a non-empty string", "INVALID_WORKSPACE_PATH")
        candidate = Path(root_path).expanduser()
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as error:
            raise HarnessError(
                f'workspace directory "{root_path}" does not exist',
                "FS_NOT_FOUND",
                cause=error,
            ) from error
        if not resolved.is_dir():
            raise HarnessError(
                f'workspace path "{resolved}" is not a directory',
                "FS_NOT_DIRECTORY",
            )

        canonical = _canonical_key(resolved)
        now = _utc_now()
        cleaned_name = name.strip() if isinstance(name, str) and name.strip() else None

        with self._lock:
            for existing in self._records.values():
                if _canonical_key(Path(existing.rootPath)) == canonical:
                    existing.lastOpenedAt = now
                    if cleaned_name is not None:
                        existing.name = cleaned_name
                    self._save()
                    return WorkspaceRecord(**existing.to_dict())

            default_name = resolved.name or str(resolved)
            record = WorkspaceRecord(
                id=str(uuid.uuid4()),
                name=cleaned_name or default_name,
                rootPath=str(resolved),
                createdAt=now,
                lastOpenedAt=now,
                archived=False,
                pinned=False,
            )
            self._records[record.id] = record
            self._save()
            return WorkspaceRecord(**record.to_dict())

    def update(
        self,
        workspace_id: str,
        *,
        name: str | None = None,
        archived: bool | None = None,
        pinned: bool | None = None,
    ) -> WorkspaceRecord:
        """Update mutable workspace metadata and persist atomically.

        :param workspace_id: target workspace id.
        :param name: replacement display name when provided.
        :param archived: replacement archive flag when provided.
        :param pinned: replacement pin flag when provided.
        :returns: the updated record.
        :raises HarnessError: ``WORKSPACE_NOT_FOUND`` or ``INVALID_REQUEST``.
        """
        with self._lock:
            record = self._records.get(workspace_id)
            if record is None:
                raise HarnessError(
                    f'workspace "{workspace_id}" not found',
                    "WORKSPACE_NOT_FOUND",
                    details={"workspaceId": workspace_id},
                )
            if name is not None:
                stripped = name.strip()
                if not stripped:
                    raise HarnessError("workspace name cannot be empty", "INVALID_REQUEST")
                record.name = stripped
            if archived is not None:
                record.archived = bool(archived)
            if pinned is not None:
                record.pinned = bool(pinned)
            self._save()
            return WorkspaceRecord(**record.to_dict())

    def touch(self, workspace_id: str) -> WorkspaceRecord:
        """Stamp ``lastOpenedAt`` with the current UTC instant.

        :param workspace_id: target workspace id.
        :returns: the updated record.
        :raises HarnessError: ``WORKSPACE_NOT_FOUND`` when absent.
        """
        with self._lock:
            record = self._records.get(workspace_id)
            if record is None:
                raise HarnessError(
                    f'workspace "{workspace_id}" not found',
                    "WORKSPACE_NOT_FOUND",
                    details={"workspaceId": workspace_id},
                )
            record.lastOpenedAt = _utc_now()
            self._save()
            return WorkspaceRecord(**record.to_dict())

    def delete(self, workspace_id: str) -> None:
        """Delete one workspace record from the catalog.

        :param workspace_id: target workspace id.
        :raises HarnessError: ``WORKSPACE_NOT_FOUND`` when absent.
        """
        with self._lock:
            if workspace_id not in self._records:
                raise HarnessError(
                    f'workspace "{workspace_id}" not found',
                    "WORKSPACE_NOT_FOUND",
                    details={"workspaceId": workspace_id},
                )
            del self._records[workspace_id]
            self._save()


# ---------------------------------------------------------------------------
# Host directory picker browse backend
# ---------------------------------------------------------------------------


def _windows_drives() -> list[dict[str, Any]]:
    """Enumerate mounted Windows drive roots (``C:\\``, ``D:\\``, ...)."""
    entries: list[dict[str, Any]] = []
    for letter in string.ascii_uppercase:
        drive = f"{letter}:\\"
        try:
            if os.path.exists(drive):
                entries.append(
                    {
                        "name": drive,
                        "path": drive,
                        "isDir": True,
                        "hasGit": False,
                    }
                )
        except OSError:
            continue
    return entries


def _has_git_dir(directory: Path) -> bool:
    """Return ``True`` when ``directory`` contains a ``.git`` entry."""
    try:
        return (directory / ".git").exists()
    except OSError:
        return False


def browse_directory(path: str | None = None) -> dict[str, Any]:
    """List subdirectories of ``path`` for the host directory picker.

    On Windows, passing ``None`` or an empty string lists available drive roots
    (``C:\\``, ``D:\\``, ...). On POSIX, an empty path defaults to the user's
    home directory.

    :param path: directory path to browse, or ``None``/``""`` for the root view.
    :returns: ``{"current", "parent", "entries": [{"name", "path", "isDir", "hasGit"}]}``.
    :raises HarnessError: ``FS_NOT_FOUND`` or ``FS_NOT_DIRECTORY`` when invalid.
    """
    raw = (path or "").strip()
    if not raw:
        if os.name == "nt":
            return {
                "current": "",
                "parent": None,
                "entries": _windows_drives(),
            }
        raw = str(Path.home())

    candidate = Path(raw).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise HarnessError(
            f'directory "{raw}" does not exist',
            "FS_NOT_FOUND",
            cause=error,
        ) from error
    if not resolved.is_dir():
        raise HarnessError(
            f'path "{resolved}" is not a directory',
            "FS_NOT_DIRECTORY",
        )

    entries: list[dict[str, Any]] = []
    try:
        with os.scandir(resolved) as iterator:
            for item in iterator:
                try:
                    is_dir = item.is_dir(follow_symlinks=True)
                except OSError:
                    continue
                if not is_dir:
                    continue
                entry_path = Path(item.path)
                entries.append(
                    {
                        "name": item.name,
                        "path": str(entry_path),
                        "isDir": True,
                        "hasGit": _has_git_dir(entry_path),
                    }
                )
    except OSError as error:
        raise HarnessError(
            f'cannot read directory "{resolved}": {error}',
            "FS_PERMISSION_DENIED",
            cause=error,
        ) from error

    entries.sort(key=lambda item: (item["name"].lower(), item["name"]))

    parent: str | None
    if resolved.parent == resolved:
        parent = "" if os.name == "nt" else None
    else:
        parent = str(resolved.parent)

    return {
        "current": str(resolved),
        "parent": parent,
        "entries": entries,
    }


# ---------------------------------------------------------------------------
# Host open-in-app launcher
# ---------------------------------------------------------------------------


def _probe_executable(candidates: list[str], extra_paths: list[Path] | None = None) -> str | None:
    """Resolve the first available executable on ``PATH`` or explicit fallback paths."""
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    for path in extra_paths or ():
        try:
            if path.is_file():
                return str(path)
        except OSError:
            continue
    return None


def _open_in_app_specs() -> list[dict[str, Any]]:
    """Build platform-appropriate launcher specs probed against the current host."""
    specs: list[dict[str, Any]] = []
    platform = sys.platform

    # VS Code
    vscode_fallbacks: list[Path] = []
    if platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            vscode_fallbacks.append(Path(local_app) / "Programs" / "Microsoft VS Code" / "Code.exe")
    elif platform == "darwin":
        vscode_fallbacks.append(Path("/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"))
    vscode_exe = _probe_executable(["code", "code.cmd", "code.exe"], vscode_fallbacks)
    if vscode_exe:
        specs.append({"id": "vscode", "name": "VS Code", "available": True, "_exe": vscode_exe})

    # Cursor
    cursor_fallbacks: list[Path] = []
    if platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            cursor_fallbacks.append(Path(local_app) / "Programs" / "cursor" / "Cursor.exe")
    elif platform == "darwin":
        cursor_fallbacks.append(Path("/Applications/Cursor.app/Contents/Resources/app/bin/cursor"))
    cursor_exe = _probe_executable(["cursor", "cursor.cmd", "cursor.exe"], cursor_fallbacks)
    if cursor_exe:
        specs.append({"id": "cursor", "name": "Cursor", "available": True, "_exe": cursor_exe})

    # Native file manager
    if platform == "win32":
        explorer_exe = _probe_executable(["explorer.exe", "explorer"]) or "explorer.exe"
        specs.append({"id": "explorer", "name": "File Explorer", "available": True, "_exe": explorer_exe})
    elif platform == "darwin":
        specs.append({"id": "finder", "name": "Finder", "available": True, "_exe": "open"})
    else:
        xdg_open = _probe_executable(["xdg-open"])
        if xdg_open:
            specs.append({"id": "explorer", "name": "Files", "available": True, "_exe": xdg_open})

    # Native terminal
    if platform == "win32":
        term_exe = _probe_executable(["wt.exe", "pwsh.exe", "powershell.exe", "cmd.exe"])
        if term_exe:
            specs.append({"id": "terminal", "name": "Terminal", "available": True, "_exe": term_exe})
    elif platform == "darwin":
        specs.append({"id": "terminal", "name": "Terminal", "available": True, "_exe": "open"})
    else:
        term_exe = _probe_executable(
            ["x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal", "xterm"]
        )
        if term_exe:
            specs.append({"id": "terminal", "name": "Terminal", "available": True, "_exe": term_exe})

    return specs


def detect_open_in_apps() -> list[dict[str, Any]]:
    """Probe available local applications that can open a workspace or file path.

    :returns: list of ``{"id", "name", "available"}`` records in display order.
    """
    return [
        {"id": spec["id"], "name": spec["name"], "available": bool(spec["available"])}
        for spec in _open_in_app_specs()
    ]


def _build_launch_argv(app_id: str, exe: str, target: Path) -> list[str]:
    """Build a safe non-shell argv list to open ``target`` in ``app_id``."""
    target_dir = target if target.is_dir() else target.parent
    platform = sys.platform

    if app_id in ("vscode", "cursor"):
        return [exe, str(target)]

    if app_id == "explorer":
        if platform == "win32":
            if target.is_file():
                return [exe, f"/select,{target}"]
            return [exe, str(target)]
        return [exe, str(target_dir)]

    if app_id == "finder":
        if target.is_file():
            return ["open", "-R", str(target)]
        return ["open", str(target)]

    if app_id == "terminal":
        if platform == "win32":
            base = Path(exe).name.lower()
            if base == "wt.exe":
                return [exe, "-d", str(target_dir)]
            if base in ("pwsh.exe", "powershell.exe"):
                return [exe, "-NoExit", "-WorkingDirectory", str(target_dir)]
            return [exe, "/K", f"cd /d {target_dir}"]
        if platform == "darwin":
            return ["open", "-a", "Terminal", str(target_dir)]
        return [exe]

    raise HarnessError(f'unsupported app "{app_id}"', "APP_NOT_FOUND")


def open_path_in_app(path: str, app_id: str) -> dict[str, Any]:
    """Launch a probed local application on an existing filesystem path.

    Never invokes a shell string (``shell=False``); validates both path existence
    and app availability before spawning a detached child process.

    :param path: file or directory path to open.
    :param app_id: identifier from :func:`detect_open_in_apps` (e.g. ``vscode``,
        ``cursor``, ``explorer``, ``finder``, ``terminal``).
    :returns: ``{"ok": True, "appId": app_id, "path": resolved_path}``.
    :raises HarnessError: ``FS_NOT_FOUND`` or ``APP_NOT_FOUND`` or ``APP_LAUNCH_FAILED``.
    """
    if not isinstance(path, str) or not path.strip():
        raise HarnessError("path must be a non-empty string", "INVALID_REQUEST")
    if not isinstance(app_id, str) or not app_id.strip():
        raise HarnessError("appId must be a non-empty string", "INVALID_REQUEST")

    try:
        resolved = Path(path).expanduser().resolve(strict=True)
    except OSError as error:
        raise HarnessError(f'path "{path}" does not exist', "FS_NOT_FOUND", cause=error) from error

    specs = {spec["id"]: spec for spec in _open_in_app_specs()}
    spec = specs.get(app_id)
    if spec is None:
        raise HarnessError(f'application "{app_id}" is not available on this host', "APP_NOT_FOUND")

    argv = _build_launch_argv(app_id, spec["_exe"], resolved)
    launch_cwd = str(resolved if resolved.is_dir() else resolved.parent)
    popen_kwargs: dict[str, Any] = {
        "cwd": launch_cwd,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": os.name != "nt",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        subprocess.Popen(argv, **popen_kwargs)
    except OSError as error:
        raise HarnessError(
            f'failed to launch "{app_id}": {error}',
            "APP_LAUNCH_FAILED",
            cause=error,
        ) from error

    return {"ok": True, "appId": app_id, "path": str(resolved)}
