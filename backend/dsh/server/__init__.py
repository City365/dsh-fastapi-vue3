"""FastAPI transport: REST resources, one WebSocket stream per session.

Import :func:`create_app` with an assembled state for tests and embedding, or run
``uvicorn dsh.server.app:app`` for the process entry point.
"""

from __future__ import annotations

from .app import create_app
from .state import AppState, Settings, build_state, default_home

__all__ = ["AppState", "Settings", "build_state", "create_app", "default_home"]
