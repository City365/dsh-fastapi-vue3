"""Compaction: retention policy, summarization, and surface replacement.

The package owns the ``compaction/*`` lifecycle: selecting a balanced surface
range, summarizing it through one cache-reusing model call, and replacing that
range with a single checkpoint message. ``compaction/*`` events are log-only and
never enter the surface; the replacement is the ``user/message`` appended right
after ``compaction/summary``.

Modules:

* :mod:`dsh.compaction.types` — result records, failures, and error text.
* :mod:`dsh.compaction.checkpoint` — checkpoint source, framing, preamble.
* :mod:`dsh.compaction.tool_pairing` — tool-call/result balance over the surface.
* :mod:`dsh.compaction.config` — validated configuration and token budgets.
* :mod:`dsh.compaction.region` — range selection and the compaction transaction.
* :mod:`dsh.compaction.summarizer` — the verbatim instruction and the LLM call.
* :mod:`dsh.compaction.engine` — triggers, pressure policy, and context reports.
* :mod:`dsh.compaction.tool_result_pruner` — model-free result truncation.
"""

from __future__ import annotations

from dsh.compaction.checkpoint import (
    CHECKPOINT_PREAMBLE,
    COMPACT_CHECKPOINT_KIND,
    SUMMARY_CLOSE_TAG,
    SUMMARY_OPEN_TAG,
    compact_checkpoint_source,
    frame_summary,
    is_compact_checkpoint_source,
)
from dsh.compaction.config import (
    DEFAULT_COMPACTION_RETRIES,
    DEFAULT_HEADROOM_TOKENS,
    DEFAULT_MAX_OVERFLOW_RETRIES,
    DEFAULT_MAX_TOKENS,
    DEFAULT_RETAIN_RATIO,
    DEFAULT_THRESHOLD_RATIO,
    ModelCompactPolicyConfig,
    ResolvedCompactSpec,
    ResolvedConfig,
    ResolvedTargetPolicy,
    TargetPressureConfigError,
    resolve_compact_spec,
    resolve_config,
    resolve_target_policy,
)
from dsh.compaction.engine import BasicCompactionEngine
from dsh.compaction.region import (
    assert_no_active_compaction,
    compact_surface_region,
    inspect_compaction_entry_state,
    select_compactable_range,
    validate_surface_region,
)
from dsh.compaction.summarizer import COMPACTION_INSTRUCTION, summarize_with_llm
from dsh.compaction.tool_pairing import tool_pairing_balanced_after, tool_pairing_balanced_before
from dsh.compaction.tool_result_pruner import PruneConfig, ToolResultPruner
from dsh.compaction.types import (
    CompactionAgent,
    CompactionId,
    CompactionResult,
    CompactionTrigger,
    ManualCompactionError,
    ManualCompactionErrorCode,
    RegionDependencies,
    SummaryResult,
    SurfaceChangedError,
    error_chain,
)

__all__ = [
    "BasicCompactionEngine",
    "CHECKPOINT_PREAMBLE",
    "COMPACTION_INSTRUCTION",
    "COMPACT_CHECKPOINT_KIND",
    "CompactionAgent",
    "CompactionId",
    "CompactionResult",
    "CompactionTrigger",
    "DEFAULT_COMPACTION_RETRIES",
    "DEFAULT_HEADROOM_TOKENS",
    "DEFAULT_MAX_OVERFLOW_RETRIES",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_RETAIN_RATIO",
    "DEFAULT_THRESHOLD_RATIO",
    "ManualCompactionError",
    "ManualCompactionErrorCode",
    "ModelCompactPolicyConfig",
    "PruneConfig",
    "RegionDependencies",
    "ResolvedCompactSpec",
    "ResolvedConfig",
    "ResolvedTargetPolicy",
    "SUMMARY_CLOSE_TAG",
    "SUMMARY_OPEN_TAG",
    "SurfaceChangedError",
    "SummaryResult",
    "TargetPressureConfigError",
    "ToolResultPruner",
    "assert_no_active_compaction",
    "compact_checkpoint_source",
    "compact_surface_region",
    "error_chain",
    "frame_summary",
    "inspect_compaction_entry_state",
    "is_compact_checkpoint_source",
    "resolve_compact_spec",
    "resolve_config",
    "resolve_target_policy",
    "select_compactable_range",
    "summarize_with_llm",
    "tool_pairing_balanced_after",
    "tool_pairing_balanced_before",
    "validate_surface_region",
]
