"""FastAPI application factory and the process entry point.

Deviation: ``packages/api/gateway`` serves one typert RPC multiplexer mounted by
the Host application. This port serves plain REST resources under ``/api`` plus
one WebSocket per session, and optionally hosts the built Vue SPA itself.

Every failure leaves through :func:`_error_response`, so the body is always
``{"error": {"code": ..., "message": ...}}`` with a status derived from the
code — see ``docs/03-WIRE-API.md`` §5.
"""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Receive, Scope, Send

from dsh import __version__ as server_version
from dsh.contracts import HarnessError

from .auth import AuthManager, TokenAuthMiddleware, build_auth_router
from .mux import router as mux_router
from .routes_chat import router as chat_router
from .routes_context import router as context_router
from .routes_plugins import router as plugins_router
from .routes_phase4 import router as phase4_router
from .mcp_oauth import router as mcp_oauth_router
from .routes_phase7 import router as phase7_router
from .routes_sessions import router as sessions_router
from .routes_settings import router as settings_router
from .routes_terminal import router as terminal_router
from .routes_workspace import router as workspace_router
from .state import AppState, build_state
from .ws import router as stream_router


logger = logging.getLogger("dsh.server")

ALLOWED_ORIGINS = ("http://127.0.0.1:5273", "http://localhost:5273")
"""Vite dev-server origins allowed to call this API with credentials."""

STATUS_BY_CODE: dict[str, int] = {
    "SESSION_NOT_FOUND": 404,
    "SESSION_IMPORT_TOO_LARGE": 413,
    "SESSION_IMPORT_MISSING_ATTACHMENTS": 422,
    "SESSION_MIGRATOR_UNAVAILABLE": 503,
    "WORKSPACE_NOT_FOUND": 404,
    "WORKSPACE_REQUIRED": 400,
    "TERMINAL_NOT_FOUND": 404,
    "FS_NOT_FOUND": 404,
    "FS_SANDBOX_DENIED": 403,
    "SESSION_FORMAT_UNSUPPORTED": 409,
    "UNKNOWN_TOOL": 400,
    "INVALID_TOOL_OUTPUT": 500,
    "ABORTED": 409,
    "ABORTED_BEFORE_DISPATCH": 409,
    "LLM_ERROR": 502,
    "INVALID_REQUEST": 400,
    "INVALID_MESSAGE": 400,
    "INVALID_FRAME": 400,
    "INVALID_PROVIDER_PROFILE": 400,
    "DUPLICATE_ADAPTER": 409,
    "MODEL_NOT_FOUND": 400,
    "UNSUPPORTED_REASONING_EFFORT": 400,
    "MODEL_SWITCH_COMPACTION_FAILED": 409,
    "PRESET_NOT_FOUND": 400,
    "INTERNAL_ERROR": 500,
}
"""HTTP status per error code; unknown codes fall back to 500."""

STATUS_TEXT: dict[int, str] = {
    400: "INVALID_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    422: "INVALID_REQUEST",
    500: "INTERNAL_ERROR",
}
"""Stable code for framework-raised HTTP failures such as 404 and 405."""


def status_for_code(code: str) -> int:
    """Map a stable error code onto an HTTP status.

    :param code: machine-routing error code.
    :returns: the HTTP status the client sees.
    """
    return STATUS_BY_CODE.get(code, 500)


def error_body(code: str, message: str) -> dict[str, Any]:
    """Build the transport's single error body shape.

    :param code: machine-routing error code.
    :param message: human-readable failure text.
    :returns: ``{"error": {"code", "message"}}``.
    """
    return {"error": {"code": code, "message": message}}


def _error_response(code: str, message: str) -> JSONResponse:
    """Build a JSON error response.

    :param code: machine-routing error code.
    :param message: human-readable failure text.
    :returns: the response with the status matching ``code``.
    """
    return JSONResponse(status_code=status_for_code(code), content=error_body(code, message))


def _validation_message(error: RequestValidationError) -> str:
    """Summarize request-validation failures into one line.

    :param error: the raised validation failure.
    :returns: ``location: reason`` pairs joined by ``"; "``.
    """
    parts: list[str] = []
    for issue in error.errors():
        location = ".".join(str(item) for item in issue.get("loc", ()) if item != "body")
        parts.append(f"{location or 'body'}: {issue.get('msg', 'invalid value')}")
    return "; ".join(parts) or "request body is invalid"


def _install_error_handlers(app: FastAPI) -> None:
    """Register the transports' uniform failure handling.

    :param app: the application being built.
    """

    @app.exception_handler(HarnessError)
    async def handle_harness_error(_request: Request, error: HarnessError) -> JSONResponse:
        logger.info("request failed: %s (%s)", error.message, error.code)
        return _error_response(error.code, error.message)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, error: RequestValidationError
    ) -> JSONResponse:
        return _error_response("INVALID_REQUEST", _validation_message(error))

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(
        _request: Request, error: StarletteHTTPException
    ) -> JSONResponse:
        code = STATUS_TEXT.get(error.status_code, "HTTP_ERROR")
        detail = error.detail if isinstance(error.detail, str) else str(error.detail)
        return JSONResponse(
            status_code=error.status_code, content=error_body(code, detail or code)
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(_request: Request, error: Exception) -> JSONResponse:
        logger.exception("unhandled transport failure")
        message = str(error) or error.__class__.__name__
        return _error_response("INTERNAL_ERROR", message)


def frontend_dist() -> Path | None:
    """Locate a built SPA to host, when one exists.

    :returns: ``frontend/dist`` when it holds ``index.html``, else ``None``.
    """
    candidate = Path(__file__).resolve().parents[3] / "frontend" / "dist"
    return candidate if (candidate / "index.html").is_file() else None


class _RecordWebListener:
    """Record the socket origin of the mounted GUI as seen by ASGI."""

    def __init__(self, app: ASGIApp, state: AppState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            self.state.record_web_listener(scope.get("server"), scope.get("scheme", "http"))
        await self.app(scope, receive, send)


def _mount_spa(app: FastAPI, dist: Path) -> None:
    """Serve the built SPA with history-mode fallback to ``index.html``.

    :param app: the application being built.
    :param dist: the built frontend directory.
    """
    root = dist.resolve()
    assets = root / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa_fallback(path: str) -> FileResponse:  # pragma: no cover - built SPA only
        if path == "api" or path.startswith("api/"):
            raise StarletteHTTPException(status_code=404, detail=f"no route for /{path}")
        candidate = (root / path).resolve()
        if path and root in candidate.parents and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(root / "index.html")


def _lifespan(state: AppState) -> Callable[[FastAPI], Any]:
    """Build the lifespan handler that shuts background turns down.

    :param state: the application state.
    :returns: an async context-manager factory for ``FastAPI(lifespan=...)``.
    """

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await state.mcp.start()
        state.recover_scheduled_inboxes()
        state.schedules.start_all()
        try:
            yield
        finally:
            await state.close_async()

    return lifespan


class _DynamicPluginRoute(BaseRoute):
    """Live ASGI dispatcher for enabled Python-native plugin FastAPI sub-apps."""

    def __init__(self, state: AppState) -> None:
        self._state = state

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if scope.get("type") not in ("http", "websocket"):
            return Match.NONE, {}
        reg = getattr(self._state, "plugins", None)
        if reg is None or not hasattr(reg, "enabled_sub_apps"):
            return Match.NONE, {}
        partial: tuple[Match, Scope] | None = None
        for sub_app in reg.enabled_sub_apps():
            for route in sub_app.router.routes:
                match, child_scope = route.matches(scope)
                if match == Match.FULL:
                    return Match.FULL, {"_plugin_sub_app": sub_app, **child_scope}
                if match == Match.PARTIAL and partial is None:
                    partial = (Match.PARTIAL, {"_plugin_sub_app": sub_app, **child_scope})
        if partial is not None:
            return partial
        return Match.NONE, {}

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        sub_app = scope.get("_plugin_sub_app")
        if sub_app is None:
            raise StarletteHTTPException(status_code=404, detail="Not Found")
        clean_scope = {
            k: v
            for k, v in scope.items()
            if k not in ("_plugin_sub_app", "endpoint", "path_params", "route")
        }
        clean_scope["app"] = sub_app
        sub_app.state.dsh = self._state
        await sub_app(clean_scope, receive, send)


def create_app(state: AppState, *, auth_token: str | None = None) -> FastAPI:
    """Build the transport application around one assembled state.

    :param state: the assembled capability graph, typically from ``build_state``.
    :param auth_token: optional explicit bearer token enforcing local access control.
    :returns: the application served by ``uvicorn dsh.server.app:app``.
    """
    app = FastAPI(
        title="dsh-py",
        version=server_version,
        lifespan=_lifespan(state),
        description="FastAPI port of the DeepSeek Harness transport (REST + WebSocket + Mux).",
    )
    auth = AuthManager.from_environment(state.home, explicit_token=auth_token)
    app.state.dsh = state
    app.state.auth = auth
    app.add_middleware(TokenAuthMiddleware, auth=auth)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(ALLOWED_ORIGINS),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(build_auth_router(auth))
    app.include_router(context_router)
    app.include_router(plugins_router)
    app.include_router(mcp_oauth_router)
    app.include_router(phase7_router)
    app.include_router(phase4_router)
    app.include_router(sessions_router)
    app.include_router(chat_router)
    app.include_router(settings_router)
    app.include_router(workspace_router)
    app.include_router(terminal_router)
    app.include_router(stream_router)
    app.include_router(mux_router)
    app.router.routes.append(_DynamicPluginRoute(state))
    _install_error_handlers(app)

    dist = frontend_dist()
    if dist is not None:
        app.add_middleware(_RecordWebListener, state=state)
        _mount_spa(app, dist)
    else:
        logger.info("no built frontend at frontend/dist; serving API only")
    return app


app = create_app(build_state())
"""Module-level application for ``uvicorn dsh.server.app:app``."""


__all__ = [
    "ALLOWED_ORIGINS",
    "STATUS_BY_CODE",
    "app",
    "create_app",
    "error_body",
    "frontend_dist",
    "status_for_code",
]
