"""Measurement vocabulary for replay token metering.

Port of ``packages/llm/token-meter/src/types.ts`` in the flat form
``docs/05-COMPACTION-AND-USAGE.md`` §1.2 fixes: the TypeScript union baseline
becomes ``baseline_kind`` plus its payload fields.

Measurement values are detached and immutable; a caller may keep one across
further appends and read it as the snapshot it was taken from.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ...contracts.llm import TokenUsage

__all__ = ["ContextPressure", "TokenMeasurement", "TokenMeasurementBaseline", "TokenSurfaceNode"]

TokenMeasurementBaseline = Literal["none", "estimated", "usage"]
"""Which anchor a measurement's baseline came from.

``usage`` reuses the provider-reported prompt size of the latest settled call;
``estimated`` is the complete heuristic reprice; ``none`` means nothing has been
logged yet.
"""


@dataclass(frozen=True, slots=True)
class TokenSurfaceNode:
    """One token-priced node in the current ordered session surface."""

    seq: int
    """Durable sequence number of the surface event."""

    tokens: int
    """Request-pressure tokens for the node under the measured route."""

    heuristic_tokens: int
    """Route-independent fixed-heuristic price of the same message."""


@dataclass(frozen=True, slots=True)
class TokenMeasurement:
    """Detached request-pressure and surface snapshot at one consumed log revision."""

    log_revision: int
    """Number of durable events consumed; equal to the next unread event ``seq``."""

    baseline_kind: TokenMeasurementBaseline
    """Anchor kind used for this measurement."""

    baseline_tokens: int
    """Token size of that anchor."""

    baseline_usage: TokenUsage | None
    """Provider usage behind a ``usage`` baseline, else ``None``."""

    surface_delta_tokens: int
    """Signed reprice of the current surface relative to the anchor."""

    total_tokens: int
    """Non-negative current request pressure; never below zero."""

    surface_tokens: int
    """Total route-priced request tokens across the current surface."""

    nodes: tuple[TokenSurfaceNode, ...]
    """Current surface nodes in positional head-to-tail order."""


@dataclass(frozen=True, slots=True)
class ContextPressure:
    """Latest provider-reported prompt size and the route's context capacity.

    Fields are ``None`` until their source event is logged. ``pressure_tokens``
    is prompt-side only, so it holds still while a turn streams.
    """

    pressure_tokens: int | None
    context_window: int | None
