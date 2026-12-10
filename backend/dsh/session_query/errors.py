"""Typed errors for session-query operations (1:1 port of ``session-query/src/config.ts``)."""

from __future__ import annotations

from dsh.contracts.errors import HarnessError

SESSION_QUERY_READ_WINDOW_MAX = 20

__all__ = ["SESSION_QUERY_READ_WINDOW_MAX", "SessionQueryError"]


class SessionQueryError(HarnessError):
    """Structured error raised by ``session-query`` and ``session-query-sqlite``."""

    def __init__(self, message: str, code: str = "SESSION_QUERY_ERROR") -> None:
        super().__init__(message, code)
