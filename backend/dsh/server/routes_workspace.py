"""REST routes for workspaces, host directory browsing, open-in-app, and workspace files.

Resolves :class:`~dsh.workspace.WorkspaceStore` and
:class:`~dsh.workspace.WorkspaceFileService` from ``request.app.state.dsh``
with a lazy-creation fallback so standalone router tests work even when
``AppState`` has not pre-wired those attributes.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from dsh.contracts import HarnessError
from dsh.workspace import (
    WorkspaceFileService,
    WorkspaceStore,
    browse_directory,
    detect_open_in_apps,
    open_path_in_app,
    pick_native_directory,
)

from .state import default_home

__all__ = ["router"]

router = APIRouter(prefix="/api", tags=["workspace"])

_STATUS_BY_CODE: dict[str, int] = {
    "WORKSPACE_NOT_FOUND": 404,
    "SESSION_NOT_FOUND": 404,
    "FS_NOT_FOUND": 404,
    "APP_NOT_FOUND": 404,
    "FS_SANDBOX_DENIED": 403,
    "FS_PERMISSION_DENIED": 403,
    "FS_NOT_DIRECTORY": 400,
    "FS_IS_DIRECTORY": 400,
    "INVALID_WORKSPACE_PATH": 400,
    "INVALID_REQUEST": 400,
    "PICKER_BUSY": 409,
    "APP_LAUNCH_FAILED": 500,
}


def _error_response(error: HarnessError) -> JSONResponse:
    """Translate a domain ``HarnessError`` into the standard JSON error envelope."""
    status = _STATUS_BY_CODE.get(error.code, 500)
    return JSONResponse(
        status_code=status,
        content={"error": {"code": error.code, "message": error.message}},
    )


def _workspace_store(request: Request) -> WorkspaceStore:
    """Resolve or lazily attach the process :class:`WorkspaceStore`."""
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None:
        existing = getattr(dsh_state, "workspaces", None) or getattr(dsh_state, "workspace_store", None)
        if isinstance(existing, WorkspaceStore):
            return existing
        store = WorkspaceStore(dsh_state.home)
        setattr(dsh_state, "workspaces", store)
        return store

    existing_app = getattr(request.app.state, "workspaces", None)
    if isinstance(existing_app, WorkspaceStore):
        return existing_app
    store = WorkspaceStore(default_home())
    request.app.state.workspaces = store
    return store


def _file_service(request: Request) -> WorkspaceFileService:
    """Resolve or lazily attach the process :class:`WorkspaceFileService`."""
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None:
        existing = getattr(dsh_state, "workspace_files", None) or getattr(dsh_state, "file_service", None)
        if isinstance(existing, WorkspaceFileService):
            return existing
        service = WorkspaceFileService()
        setattr(dsh_state, "workspace_files", service)
        return service

    existing_app = getattr(request.app.state, "workspace_files", None)
    if isinstance(existing_app, WorkspaceFileService):
        return existing_app
    service = WorkspaceFileService()
    request.app.state.workspace_files = service
    return service


def _session_root(request: Request, session_id: str) -> str:
    """Resolve the workspace root directory for ``session_id``."""
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is None:
        raise HarnessError(f'session "{session_id}" not found', "SESSION_NOT_FOUND")
    session = dsh_state.session(session_id)
    header_cwd = getattr(session.header, "cwd", None)
    if isinstance(header_cwd, str) and header_cwd.strip():
        return header_cwd
    settings = getattr(dsh_state, "settings", None)
    settings_cwd = getattr(settings, "cwd", None) if settings is not None else None
    if isinstance(settings_cwd, str) and settings_cwd.strip():
        return settings_cwd
    return str(Path.cwd())


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class CreateWorkspaceBody(BaseModel):
    """Request body for ``POST /api/workspaces``."""

    rootPath: str | None = Field(default=None)
    path: str | None = Field(default=None)
    name: str | None = Field(default=None)


class UpdateWorkspaceBody(BaseModel):
    """Request body for ``PATCH /api/workspaces/{workspace_id}``."""

    name: str | None = Field(default=None)
    archived: bool | None = Field(default=None)
    pinned: bool | None = Field(default=None)
    touch: bool | None = Field(default=None)


class OpenInAppBody(BaseModel):
    """Request body for ``POST /api/open-in-app/open``."""

    path: str
    appId: str | None = Field(default=None)
    app: str | None = Field(default=None)


class PickDirectoryBody(BaseModel):
    """Optional request body for ``POST /api/directories/pick``."""

    title: str | None = Field(default=None)
    initialDir: str | None = Field(default=None)


# ---------------------------------------------------------------------------
# Workspace CRUD routes
# ---------------------------------------------------------------------------


@router.get("/workspaces")
async def list_workspaces(
    request: Request,
    include_archived: bool = Query(True, alias="includeArchived"),
) -> dict[str, Any]:
    """List persisted workspaces."""
    store = _workspace_store(request)
    return {
        "workspaces": [
            record.to_dict() for record in store.list(include_archived=include_archived)
        ]
    }


@router.post("/workspaces")
async def create_workspace(body: CreateWorkspaceBody, request: Request) -> Any:
    """Create or deduplicate a workspace for an existing directory."""
    store = _workspace_store(request)
    raw_path = body.rootPath if body.rootPath is not None else (body.path or "")
    state = getattr(request.app.state, "dsh", None)
    try:
        record = store.create(raw_path, name=body.name)
    except HarnessError as error:
        return _error_response(error)
    if state is not None and hasattr(state, "ctx"):
        state.ctx.emit("workspaces/changed", {"kind": "created", "workspace": record.to_dict()})
    return {"workspace": record.to_dict()}


@router.patch("/workspaces/{workspace_id}")
async def update_workspace(
    workspace_id: str,
    body: UpdateWorkspaceBody,
    request: Request,
) -> Any:
    """Update workspace metadata (name, archived, pinned, or touch)."""
    store = _workspace_store(request)
    try:
        record = store.update(
            workspace_id,
            name=body.name,
            archived=body.archived,
            pinned=body.pinned,
        )
        if body.touch:
            record = store.touch(workspace_id)
    except HarnessError as error:
        return _error_response(error)
    state = getattr(request.app.state, "dsh", None)
    if state is not None and hasattr(state, "ctx"):
        state.ctx.emit("workspaces/changed", {"kind": "updated", "workspace": record.to_dict()})
    return {"workspace": record.to_dict()}


@router.delete("/workspaces/{workspace_id}")
async def delete_workspace(workspace_id: str, request: Request) -> Any:
    """Remove a workspace from the catalog."""
    store = _workspace_store(request)
    try:
        store.delete(workspace_id)
    except HarnessError as error:
        return _error_response(error)
    state = getattr(request.app.state, "dsh", None)
    if state is not None and hasattr(state, "ctx"):
        state.ctx.emit("workspaces/changed", {"kind": "deleted", "workspaceId": workspace_id})
    return {"ok": True}


# ---------------------------------------------------------------------------
# Directory picker & Open-in-App routes
# ---------------------------------------------------------------------------


@router.get("/directories/browse")
async def browse_directories(path: str | None = Query(None)) -> Any:
    """Browse host directories (or Windows drive roots when ``path`` is empty)."""
    try:
        return browse_directory(path)
    except HarnessError as error:
        return _error_response(error)


@router.post("/directories/pick")
@router.post("/fs/pick-directory")
async def pick_directory(
    request: Request,
    body: PickDirectoryBody | None = None,
) -> Any:
    """Invoke the host OS native folder selection dialog."""
    payload = body or PickDirectoryBody()
    # Allow test/app override without opening a GUI dialog during automated tests.
    picker_override = getattr(request.app.state, "native_directory_picker", None)
    try:
        if callable(picker_override):
            return await picker_override(title=payload.title, initial_dir=payload.initialDir)
        return await pick_native_directory(title=payload.title, initial_dir=payload.initialDir)
    except HarnessError as error:
        return _error_response(error)


@router.get("/open-in-app/apps")
async def list_open_in_apps() -> dict[str, Any]:
    """Return available local applications for Open-in-App actions."""
    return {"apps": detect_open_in_apps()}


@router.post("/open-in-app/open")
async def open_in_app(body: OpenInAppBody) -> Any:
    """Launch a probed local application on the requested path."""
    app_id = body.appId or body.app or ""
    try:
        return open_path_in_app(body.path, app_id)
    except HarnessError as error:
        return _error_response(error)


# ---------------------------------------------------------------------------
# Session-scoped workspace file routes
# ---------------------------------------------------------------------------


@router.get("/sessions/{session_id}/files/tree")
async def read_session_file_tree(
    session_id: str,
    request: Request,
    path: str = Query(""),
    depth: int = Query(3, ge=1, le=10),
    max_entries: int = Query(500, ge=1, le=5000, alias="maxEntries"),
) -> Any:
    """List the workspace file tree confined to one session's working directory."""
    files = _file_service(request)
    try:
        root = _session_root(request, session_id)
        return files.list_tree(root, rel_path=path, max_depth=depth, max_entries=max_entries)
    except HarnessError as error:
        return _error_response(error)


@router.get("/sessions/{session_id}/files/read")
async def read_session_file(
    session_id: str,
    request: Request,
    path: str = Query(..., description="Workspace-relative path to read"),
    offset: int = Query(1, ge=1),
    limit: int = Query(500, ge=1, le=5000),
) -> Any:
    """Read one workspace file (text or image dataUrl) inside the session's root."""
    files = _file_service(request)
    try:
        root = _session_root(request, session_id)
        return files.read_file(root, rel_path=path, offset=offset, limit=limit)
    except HarnessError as error:
        return _error_response(error)
