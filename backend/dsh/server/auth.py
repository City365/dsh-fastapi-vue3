"""Local token authentication and method-level access snapshots.

Mirrors ``packages/host/authentication-token`` and ``packages/api/remote-access``:
- Persistent or configured bearer token exchanged via ``GET /?token=<t>`` into an
  ``HttpOnly; SameSite=Strict`` cookie (``dsh_session``) or presented via
  ``Authorization: Bearer <t>`` / ``X-DSH-Token`` / WS ``?token=<t>``.
- Enforced whenever ``DSH_AUTH_TOKEN`` or ``DSH_AUTH_REQUIRED=1`` is set (or an
  explicit ``auth_token`` is supplied to :func:`dsh.server.app.create_app`).
"""

from __future__ import annotations

import hmac
import os
import secrets
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response, WebSocket
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

__all__ = [
    "AUTH_COOKIE_NAME",
    "AuthManager",
    "TokenAuthMiddleware",
    "build_auth_router",
]

AUTH_COOKIE_NAME = "dsh_session"
_TOKEN_FILENAME = ".auth-token"
_PUBLIC_PATHS = frozenset({"/api/health", "/api/auth/connect", "/api/auth/status"})

DEFAULT_OWNER_ACCESS: dict[str, bool] = {
    "session/create": True,
    "session/prompt": True,
    "session/cancel": True,
    "session/delete": True,
    "settings/write": True,
    "fileUploads/upload": True,
    "workspace/manage": True,
    "terminal/open": True,
}


class AuthManager:
    """Owns the deployment token and request/cookie admission checks."""

    def __init__(self, *, token: str | None = None, enabled: bool = False) -> None:
        self._token = token
        self._enabled = enabled and bool(token)

    @classmethod
    def from_environment(cls, home: Path, *, explicit_token: str | None = None) -> "AuthManager":
        """Build an auth manager from explicit token or environment flags."""
        if explicit_token:
            return cls(token=explicit_token, enabled=True)
        env_token = os.environ.get("DSH_AUTH_TOKEN")
        if env_token:
            return cls(token=env_token.strip(), enabled=True)
        if os.environ.get("DSH_AUTH_REQUIRED", "").lower() in ("1", "true", "yes"):
            token_path = home / _TOKEN_FILENAME
            if token_path.is_file():
                stored = token_path.read_text(encoding="utf-8").strip()
                if stored:
                    return cls(token=stored, enabled=True)
            generated = secrets.token_urlsafe(32)
            home.mkdir(parents=True, exist_ok=True)
            token_path.write_text(generated + "\n", encoding="utf-8")
            return cls(token=generated, enabled=True)
        return cls(token=None, enabled=False)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def token(self) -> str | None:
        return self._token

    def verify_token(self, candidate: str | None) -> bool:
        if not self._enabled:
            return True
        if not candidate or not self._token:
            return False
        return hmac.compare_digest(candidate, self._token)

    def extract_request_token(self, request: Request) -> str | None:
        auth = request.headers.get("authorization")
        if auth and auth.lower().startswith("bearer "):
            return auth[7:].strip()
        header = request.headers.get("x-dsh-token")
        if header:
            return header.strip()
        cookie = request.cookies.get(AUTH_COOKIE_NAME)
        if cookie:
            return cookie.strip()
        query = request.query_params.get("token")
        if query:
            return query.strip()
        return None

    def extract_ws_token(self, websocket: WebSocket) -> str | None:
        auth = websocket.headers.get("authorization")
        if auth and auth.lower().startswith("bearer "):
            return auth[7:].strip()
        cookie = websocket.cookies.get(AUTH_COOKIE_NAME)
        if cookie:
            return cookie.strip()
        query = websocket.query_params.get("token")
        if query:
            return query.strip()
        return None

    def is_request_authenticated(self, request: Request) -> bool:
        if not self._enabled:
            return True
        return self.verify_token(self.extract_request_token(request))

    def is_ws_authenticated(self, websocket: WebSocket) -> bool:
        if not self._enabled:
            return True
        return self.verify_token(self.extract_ws_token(websocket))

    def access_snapshot(self, authenticated: bool) -> dict[str, Any]:
        """Project method-level permissions matching DSH ``useAccess``."""
        if not self._enabled or authenticated:
            return {"principal": "owner", "methods": dict(DEFAULT_OWNER_ACCESS)}
        return {
            "principal": "anonymous",
            "methods": {key: False for key in DEFAULT_OWNER_ACCESS},
        }


class TokenAuthMiddleware(BaseHTTPMiddleware):
    """Gate ``/api/*`` routes and exchange ``/?token=...`` into an HttpOnly cookie."""

    def __init__(self, app: Any, auth: AuthManager) -> None:
        super().__init__(app)
        self._auth = auth

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        if not self._auth.enabled:
            return await call_next(request)

        path = request.url.path
        # Browser entry-URL exchange: `/?token=...` sets HttpOnly cookie and strips query token.
        if path == "/" and "token" in request.query_params:
            candidate = request.query_params.get("token")
            if self._auth.verify_token(candidate):
                redirect = RedirectResponse(url="/", status_code=302)
                redirect.set_cookie(
                    AUTH_COOKIE_NAME,
                    candidate or "",
                    httponly=True,
                    samesite="strict",
                    secure=request.url.scheme == "https",
                    max_age=30 * 24 * 3600,
                )
                return redirect
            return JSONResponse(
                status_code=401,
                content={"error": {"code": "UNAUTHORIZED", "message": "invalid authentication token"}},
            )

        if path.startswith("/api/") and path not in _PUBLIC_PATHS:
            if not self._auth.is_request_authenticated(request):
                return JSONResponse(
                    status_code=401,
                    content={"error": {"code": "UNAUTHORIZED", "message": "authentication required"}},
                )

        return await call_next(request)


def build_auth_router(auth: AuthManager) -> APIRouter:
    """Expose ``/api/auth/connect``, ``/api/auth/status``, and ``/api/access``."""
    router = APIRouter(prefix="/api", tags=["auth"])

    @router.post("/auth/connect")
    async def auth_connect(request: Request) -> Response:
        body: dict[str, Any] = {}
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        candidate = body.get("token") if isinstance(body, dict) else None
        if not isinstance(candidate, str):
            candidate = auth.extract_request_token(request)
        if not auth.verify_token(candidate):
            return JSONResponse(
                status_code=401,
                content={"error": {"code": "UNAUTHORIZED", "message": "invalid authentication token"}},
            )
        response = JSONResponse({"ok": True, "authenticated": True})
        if auth.enabled and candidate:
            response.set_cookie(
                AUTH_COOKIE_NAME,
                candidate,
                httponly=True,
                samesite="strict",
                secure=request.url.scheme == "https",
                max_age=30 * 24 * 3600,
            )
        return response

    @router.get("/auth/status")
    async def auth_status(request: Request) -> dict[str, Any]:
        return {
            "required": auth.enabled,
            "authenticated": auth.is_request_authenticated(request),
        }

    @router.get("/access")
    async def access(request: Request) -> dict[str, Any]:
        return auth.access_snapshot(auth.is_request_authenticated(request))

    return router
