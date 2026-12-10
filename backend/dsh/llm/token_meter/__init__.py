"""Exact-ish token accounting for the ported agent loop.

Three faces, one estimator:

* :mod:`dsh.llm.token_meter.estimate` — the fixed-density heuristic price of a
  message, a block, or a tool-schema list;
* :mod:`dsh.llm.token_meter.meter` — :class:`TokenMeter`, which replays a session
  and reports request pressure and the priced surface;
* :mod:`dsh.llm.token_meter.usage` — provider-reported per-turn and per-session
  usage plus compaction savings, priced through :mod:`dsh.llm.pricing`.
"""

from __future__ import annotations

from .estimate import (
    BLOCK_OVERHEAD,
    CHARS_PER_TOKEN,
    ROLE_OVERHEAD,
    estimate_content,
    estimate_message,
    estimate_structural_block,
    estimate_system_message,
    estimate_tools_tokens,
)
from .meter import TokenMeter, canonical_header, header_equals, price_surface, usage_tokens
from .types import ContextPressure, TokenMeasurement, TokenMeasurementBaseline, TokenSurfaceNode
from .usage import SessionUsage, TurnUsage, session_usage, turn_usage

__all__ = [
    "BLOCK_OVERHEAD",
    "CHARS_PER_TOKEN",
    "ROLE_OVERHEAD",
    "ContextPressure",
    "SessionUsage",
    "TokenMeasurement",
    "TokenMeasurementBaseline",
    "TokenMeter",
    "TokenSurfaceNode",
    "TurnUsage",
    "canonical_header",
    "estimate_content",
    "estimate_message",
    "estimate_structural_block",
    "estimate_system_message",
    "estimate_tools_tokens",
    "header_equals",
    "price_surface",
    "session_usage",
    "turn_usage",
    "usage_tokens",
]
