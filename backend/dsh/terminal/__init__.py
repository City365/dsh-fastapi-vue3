"""Persistent interactive PTY/piped terminal sessions."""

from __future__ import annotations

from .manager import (
    DEFAULT_COLS,
    DEFAULT_HISTORY_LIMIT_BYTES,
    DEFAULT_ROWS,
    TerminalManager,
    TerminalSession,
)

__all__ = [
    "DEFAULT_COLS",
    "DEFAULT_HISTORY_LIMIT_BYTES",
    "DEFAULT_ROWS",
    "TerminalManager",
    "TerminalSession",
]
