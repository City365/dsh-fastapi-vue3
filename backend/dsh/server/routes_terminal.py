"""REST and WebSocket routes for per-session persistent PTY/piped terminals.

Resolves :class:`~dsh.terminal.TerminalManager` from ``app.state.dsh`` with a
lazy-creation fallback so standalone router tests operate cleanly without
pre-wiring ``AppState``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from dsh.contracts import HarnessError
from dsh.terminal import DEFAULT_COLS, DEFAULT_ROWS, TerminalManager

__all__ = ["router"]

logger = logging.getLogger("dsh.server.terminal")

router = APIRouter(tags=["terminal"])

_QUEUE_LIMIT = 1024

_STATUS_BY_CODE: dict[str, int] = {
    "SESSION_NOT_FOUND": 404,
    "TERMINAL_NOT_FOUND": 404,
    "FS_NOT_FOUND": 404,
    "SHELL_NOT_FOUND": 400,
    "FS_NOT_DIRECTORY": 400,
    "INVALID_REQUEST": 400,
    "TERMINAL_CLOSED": 409,
    "TERMINAL_SPAWN_FAILED": 500,
}


def _error_response(error: HarnessError) -> JSONResponse:
    status = _STATUS_BY_CODE.get(error.code, 500)
    return JSONResponse(
        status_code=status,
        content={"error": {"code": error.code, "message": error.message}},
    )


def _terminal_manager(app: Any) -> TerminalManager:
    """Resolve or lazily attach the process :class:`TerminalManager`."""
    dsh_state = getattr(app.state, "dsh", None)
    if dsh_state is not None:
        existing = getattr(dsh_state, "terminals", None) or getattr(dsh_state, "terminal_manager", None)
        if isinstance(existing, TerminalManager):
            return existing
        manager = TerminalManager()
        setattr(dsh_state, "terminals", manager)
        return manager

    existing_app = getattr(app.state, "terminals", None)
    if isinstance(existing_app, TerminalManager):
        return existing_app
    manager = TerminalManager()
    app.state.terminals = manager
    return manager


def _resolve_session_cwd(request: Request, session_id: str, requested_cwd: str | None) -> str:
    """Validate session existence (when ``dsh`` is attached) and pick terminal cwd."""
    dsh_state = getattr(request.app.state, "dsh", None)
    session_cwd: str | None = None
    if dsh_state is not None:
        session = dsh_state.session(session_id)
        header_cwd = getattr(session.header, "cwd", None)
        if isinstance(header_cwd, str) and header_cwd.strip():
            session_cwd = header_cwd
        else:
            settings = getattr(dsh_state, "settings", None)
            settings_cwd = getattr(settings, "cwd", None) if settings is not None else None
            if isinstance(settings_cwd, str) and settings_cwd.strip():
                session_cwd = settings_cwd

    if isinstance(requested_cwd, str) and requested_cwd.strip():
        return requested_cwd.strip()
    if session_cwd:
        return session_cwd
    return str(Path.cwd())


def _ensure_session_exists(request: Request, session_id: str) -> None:
    dsh_state = getattr(request.app.state, "dsh", None)
    if dsh_state is not None:
        dsh_state.session(session_id)


class CreateTerminalBody(BaseModel):
    """Request body for ``POST /api/sessions/{session_id}/terminals``."""

    cwd: str | None = Field(default=None)
    shell: str | None = Field(default=None)
    cols: int = Field(default=DEFAULT_COLS, ge=10, le=500)
    rows: int = Field(default=DEFAULT_ROWS, ge=5, le=200)


@router.get("/api/sessions/{session_id}/terminals")
async def list_terminals(session_id: str, request: Request) -> Any:
    """List persistent terminals attached to ``session_id``."""
    try:
        _ensure_session_exists(request, session_id)
    except HarnessError as error:
        return _error_response(error)
    manager = _terminal_manager(request.app)
    return {"terminals": [term.to_dict() for term in manager.list(session_id)]}


@router.post("/api/sessions/{session_id}/terminals")
async def create_terminal(
    session_id: str,
    request: Request,
    body: CreateTerminalBody | None = Body(default=None),
) -> Any:
    """Create a persistent interactive terminal for ``session_id``."""
    payload = body or CreateTerminalBody()
    manager = _terminal_manager(request.app)
    try:
        cwd = _resolve_session_cwd(request, session_id, payload.cwd)
        term = await manager.create(
            session_id,
            cwd=cwd,
            shell=payload.shell,
            cols=payload.cols,
            rows=payload.rows,
        )
    except HarnessError as error:
        return _error_response(error)
    return {"terminal": term.to_dict()}


@router.delete("/api/sessions/{session_id}/terminals/{terminal_id}")
async def delete_terminal(session_id: str, terminal_id: str, request: Request) -> Any:
    """Close and remove one terminal from ``session_id``."""
    manager = _terminal_manager(request.app)
    try:
        _ensure_session_exists(request, session_id)
        await manager.close(session_id, terminal_id)
    except HarnessError as error:
        return _error_response(error)
    return {"ok": True}


def _enqueue(outbound: asyncio.Queue[dict[str, Any] | None], frame: dict[str, Any]) -> None:
    try:
        outbound.put_nowait(frame)
    except asyncio.QueueFull:
        logger.warning("terminal ws outbound queue full; dropping %s frame", frame.get("type"))


async def _reject_ws(websocket: WebSocket, code: str, message: str, close_code: int) -> None:
    with contextlib.suppress(Exception):
        await websocket.send_json({"type": "error", "error": {"code": code, "message": message}})
    with contextlib.suppress(Exception):
        await websocket.close(code=close_code)


async def _writer(websocket: WebSocket, outbound: asyncio.Queue[dict[str, Any] | None]) -> None:
    while True:
        frame = await outbound.get()
        if frame is None:
            return
        await websocket.send_json(frame)


async def _reader(
    websocket: WebSocket,
    manager: TerminalManager,
    session_id: str,
    terminal_id: str,
    outbound: asyncio.Queue[dict[str, Any] | None],
) -> None:
    while True:
        try:
            raw = await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError):
            return
        try:
            payload = json.loads(raw)
        except ValueError:
            _enqueue(
                outbound,
                {"type": "error", "error": {"code": "INVALID_FRAME", "message": "malformed JSON frame"}},
            )
            continue
        if not isinstance(payload, dict):
            _enqueue(
                outbound,
                {"type": "error", "error": {"code": "INVALID_FRAME", "message": "frame must be an object"}},
            )
            continue

        frame_type = payload.get("type")
        if frame_type == "input":
            data = payload.get("data")
            if not isinstance(data, str):
                _enqueue(
                    outbound,
                    {
                        "type": "error",
                        "error": {"code": "INVALID_FRAME", "message": "input frame requires string data"},
                    },
                )
                continue
            try:
                await manager.write(session_id, terminal_id, data)
            except HarnessError as error:
                _enqueue(
                    outbound,
                    {"type": "error", "error": {"code": error.code, "message": error.message}},
                )
        elif frame_type == "resize":
            cols = payload.get("cols")
            rows = payload.get("rows")
            if (
                not isinstance(cols, int)
                or isinstance(cols, bool)
                or not isinstance(rows, int)
                or isinstance(rows, bool)
            ):
                _enqueue(
                    outbound,
                    {
                        "type": "error",
                        "error": {"code": "INVALID_FRAME", "message": "resize requires integer cols and rows"},
                    },
                )
                continue
            try:
                await manager.resize(session_id, terminal_id, cols, rows)
            except HarnessError as error:
                _enqueue(
                    outbound,
                    {"type": "error", "error": {"code": error.code, "message": error.message}},
                )
        elif frame_type == "ping":
            _enqueue(outbound, {"type": "pong"})
        else:
            _enqueue(
                outbound,
                {
                    "type": "error",
                    "error": {"code": "INVALID_FRAME", "message": f'unknown frame type "{frame_type}"'},
                },
            )


@router.websocket("/api/sessions/{session_id}/terminals/{terminal_id}/ws")
async def terminal_websocket(websocket: WebSocket, session_id: str, terminal_id: str) -> None:
    """Attach a bidirectional WebSocket stream to one persistent terminal."""
    auth = getattr(websocket.app.state, "auth", None)
    if auth is not None and not auth.is_ws_authenticated(websocket):
        await websocket.close(code=4401)
        return

    await websocket.accept()
    manager = _terminal_manager(websocket.app)
    try:
        term = manager.get(session_id, terminal_id)
    except HarnessError as error:
        await _reject_ws(websocket, error.code, error.message, 4404)
        return

    outbound: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=_QUEUE_LIMIT)

    # Atomically snapshot buffered history and subscribe before yielding to the loop.
    initial_history = term.history()
    if initial_history:
        _enqueue(outbound, {"type": "output", "data": initial_history})

    unsubscribe_output = term.subscribe(
        lambda chunk: _enqueue(outbound, {"type": "output", "data": chunk})
    )
    unsubscribe_exit = term.subscribe_exit(
        lambda exit_code: _enqueue(outbound, {"type": "exit", "exitCode": exit_code})
    )

    tasks = {
        asyncio.create_task(_writer(websocket, outbound), name=f"dsh-term-ws-out-{terminal_id}"),
        asyncio.create_task(
            _reader(websocket, manager, session_id, terminal_id, outbound),
            name=f"dsh-term-ws-in-{terminal_id}",
        ),
    }
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        with contextlib.suppress(Exception):
            unsubscribe_output()
        with contextlib.suppress(Exception):
            unsubscribe_exit()
        with contextlib.suppress(Exception):
            await websocket.close()
