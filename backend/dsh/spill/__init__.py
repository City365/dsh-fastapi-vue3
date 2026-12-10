"""Local tool-output spill storage and retention policy.

Counterpart of ``packages/spill/spill-local`` and ``packages/spill/spill-policy``.
"""

from __future__ import annotations

from .policy import (
    CHARS_PER_TOKEN,
    DEFAULT_MAX_INLINE_CHARS,
    DEFAULT_MAX_INLINE_TOKENS,
    SpillRecord,
    SpillResult,
    SpillStore,
    encode_segment,
    estimate_tokens,
    format_spill_notice,
    has_spill_notice,
)

__all__ = [
    "CHARS_PER_TOKEN",
    "DEFAULT_MAX_INLINE_CHARS",
    "DEFAULT_MAX_INLINE_TOKENS",
    "SpillRecord",
    "SpillResult",
    "SpillStore",
    "encode_segment",
    "estimate_tokens",
    "format_spill_notice",
    "has_spill_notice",
]
