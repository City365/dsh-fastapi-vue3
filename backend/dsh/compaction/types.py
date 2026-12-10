"""Compaction vocabulary: identities, results, failures, and dependencies.

1:1 port of ``packages/compaction/compaction/src/types.ts`` (the result record),
``packages/compaction/compaction/src/index.ts`` (the manual failure class), and
the shared error text renderer used when a failed transaction records why it
closed.

Example:
    >>> error_chain(RuntimeError("inner"))  # doctest: +SKIP
    'inner'

Deviation:
    * ``CompactionId`` is a :class:`typing.NewType`, so identity carries no
      runtime brand; the port keeps the type for signature clarity only.
    * :class:`ManualCompactionError` extends
      :class:`~dsh.contracts.errors.HarnessError`, whose single ``code`` field
      carries the short failure class (``"busy"``, ``"changed"``, ...) because
      the REST contract publishes exactly those values. Other harness codes are
      upper-snake-case; these are lowercase by that contract.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NewType, Protocol, runtime_checkable

from dsh.contracts.errors import HarnessError

__all__ = [
    "CompactionAgent",
    "CompactionId",
    "CompactionResult",
    "CompactionTrigger",
    "ManualCompactionError",
    "ManualCompactionErrorCode",
    "RegionDependencies",
    "SummaryResult",
    "SurfaceChangedError",
    "error_chain",
]

CompactionId = NewType("CompactionId", str)
"""Stable identity shared by one compaction's complete durable lifecycle."""

CompactionTrigger = Literal["pressure", "context-overflow"]
"""Why automatic policy is asking a backend to consider compaction."""

ManualCompactionErrorCode = Literal["busy", "changed", "summary", "commit", "persistence"]
"""Expected failure classes for an explicit idle-session compaction request."""


class ManualCompactionError(HarnessError):
    """Expected manual-compaction failure suitable for a direct command result.

    :param code: stable failure class; ``"busy"`` may originate from any
        compaction entry path.
    :param message: backend diagnostic retained as the error message.
    :param cause: original failure, when this one wraps another.
    """

    def __init__(
        self,
        code: ManualCompactionErrorCode,
        message: str,
        *,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message, code, cause=cause)


class SurfaceChangedError(HarnessError):
    """A summary's replacement boundaries are no longer the ones it was built from.

    Distinguished from summarizer and shrink failures so a manual caller can
    report the two causes differently.
    """

    def __init__(self, message: str, cause: BaseException | None = None) -> None:
        super().__init__(message, "COMPACTION_SURFACE_CHANGED", cause=cause)


@dataclass(frozen=True, slots=True)
class CompactionResult:
    """Result of a successful compaction operation.

    :param compaction_id: identity shared by the whole durable lifecycle.
    :param source_command_id: initiating manual command, when present.
    :param start_seq: sequence of the appended ``compaction/start`` event.
    :param summary_seq: sequence of the appended ``compaction/summary`` event.
    :param end_seq: sequence of the appended ``compaction/end`` event.
    :param summary: summary content blocks produced by the backend.
    :param shadowed_range: surface-position span that was shadowed; ``start`` is
        the first replaced node and ``end`` the last, and after an earlier
        replacement ``start`` may be greater than ``end`` numerically.
    :param shadowed_seqs: all shadowed surface node sequences, in surface order.
    :param shadowed_token_count: fixed-heuristic price of the shadowed content.
    """

    compaction_id: str
    source_command_id: str | None
    start_seq: int
    summary_seq: int
    end_seq: int
    summary: list[Any]
    shadowed_range: dict[str, int]
    shadowed_seqs: list[int]
    shadowed_token_count: int


@dataclass(frozen=True, slots=True)
class SummaryResult:
    """Safe summary content plus the exact auxiliary call envelope recorded with it.

    :param summary: text-only summary blocks.
    :param raw_output: complete provider output before the text-only projection.
    :param llm_stream_call: whether the output came from one ``llm.stream()`` call.
    :param provider: provider route that wrote the summary.
    :param model: model that wrote the summary.
    :param max_tokens: generation cap the call sent, when one applied.
    :param usage: provider-reported usage for this summarization request.
    """

    summary: list[Any]
    raw_output: list[Any] | None = None
    llm_stream_call: bool = False
    provider: str = ""
    model: str = ""
    max_tokens: int | None = None
    usage: Any = None


@runtime_checkable
class CompactionAgent(Protocol):
    """Minimal agent surface compaction needs, without importing the driver."""

    @property
    def session(self) -> Any:
        """Session whose surface is compacted.

        :returns: the owning session.
        """


@dataclass
class RegionDependencies:
    """Collaborators one compaction transaction depends on.

    :param meter: conversation meter pricing the surface.
    :param summarize: one summarization call producing safe summary blocks.
    :param recover: failure-recovery hook; return ``True`` only after recording a
        durable change that makes re-deriving and retrying worthwhile.
    """

    meter: Any
    summarize: Callable[[Any, Any, Any], Awaitable[SummaryResult]]
    recover: Callable[[BaseException, Any, Sequence[int], Any], bool] = field(
        default=lambda error, agent, seqs, signal: False
    )


def error_chain(value: Any) -> str:
    """Render one failure and its causes as a single diagnostic line.

    Mirrors ``errorChain`` from ``packages/llm/llm/src/error.ts``: an error
    renders its message (or its class name when the message is empty), then its
    aggregate members, then ``": "`` and the cause — unless the cause repeats the
    message verbatim, which would only add noise.

    :param value: any raised value.
    :returns: the rendered chain; ``"<circular cause>"`` breaks a cause cycle.
    """
    path: set[int] = set()

    def render(current: Any) -> str:
        if not isinstance(current, BaseException):
            return str(current)
        if id(current) in path:
            return "<circular cause>"
        path.add(id(current))
        try:
            message = str(current) or type(current).__name__
            members = ""
            errors = getattr(current, "errors", None)
            if errors:
                members = " [" + "; ".join(render(item) for item in errors) + "]"
            cause = current.__cause__ or current.__context__
            cause_text = "" if cause is None else render(cause)
            if cause_text == "" or cause_text == message:
                suffix = ""
            else:
                suffix = f": {cause_text}"
            return f"{message}{members}{suffix}"
        finally:
            path.discard(id(current))

    return render(value)
