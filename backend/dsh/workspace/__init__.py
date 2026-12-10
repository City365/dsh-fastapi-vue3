"""Workspace persistence, host directory browsing, open-in-app, and file access."""

from __future__ import annotations

from .files import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_ENTRIES,
    DEFAULT_SKIP_DIRS,
    WorkspaceFileService,
)
from .native_picker import (
    DEFAULT_DIALOG_TITLE,
    NativePickResult,
    pick_native_directory,
)
from .store import (
    WORKSPACES_FILENAME,
    WorkspaceRecord,
    WorkspaceStore,
    browse_directory,
    detect_open_in_apps,
    open_path_in_app,
)

__all__ = [
    "DEFAULT_DIALOG_TITLE",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_SKIP_DIRS",
    "NativePickResult",
    "WORKSPACES_FILENAME",
    "WorkspaceFileService",
    "WorkspaceRecord",
    "WorkspaceStore",
    "browse_directory",
    "detect_open_in_apps",
    "open_path_in_app",
    "pick_native_directory",
]
