"""Cancellation adapters shared by the LLM adapters and the tool layer.

The port replaces ``AbortSignal`` with :class:`asyncio.Event`, per
``docs/02-BACKEND-INTERFACES.md`` §0: an event that is set means "cancelled".
``GenerateOptions`` carries no ``signal`` field in the contracts, so a caller
passes one as an extra field (``extra="allow"`` keeps it) and the adapters read
it through :func:`signal_of`.
"""

from __future__ import annotations

import asyncio
from typing import Any

__all__ = ["is_aborted", "signal_of", "wait_aborted"]


def signal_of(options: Any) -> Any:
    """Read the cancellation handle attached to one request.

    :param options: any request object that may carry a ``signal`` field.
    :returns: the attached handle, or ``None`` when the caller supplied none.
    """
    signal = getattr(options, "signal", None)
    if signal is None and isinstance(options, dict):
        signal = options.get("signal")
    return signal


def is_aborted(signal: Any) -> bool:
    """Report whether one cancellation handle is already cancelled.

    :param signal: ``asyncio.Event``, ``asyncio.Future``, or ``None``.
    :returns: ``True`` only for a set event or a cancelled future.
    """
    if signal is None:
        return False
    if isinstance(signal, asyncio.Event):
        return signal.is_set()
    is_set = getattr(signal, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    cancelled = getattr(signal, "cancelled", None)
    if callable(cancelled):
        return bool(cancelled())
    aborted = getattr(signal, "aborted", None)
    return bool(aborted) if aborted is not None else False


async def wait_aborted(signal: Any) -> None:
    """Resolve once one cancellation handle is cancelled.

    :param signal: ``asyncio.Event``, ``asyncio.Future``, or ``None``.
    :returns: when the handle is cancelled, or immediately for ``None``.
    """
    if signal is None:
        return
    if isinstance(signal, asyncio.Event):
        await signal.wait()
        return
    if isinstance(signal, asyncio.Future):
        try:
            await asyncio.shield(signal)
        except asyncio.CancelledError:
            return
        return
    while not is_aborted(signal):  # pragma: no cover - exotic third-party handle
        await asyncio.sleep(0.05)
