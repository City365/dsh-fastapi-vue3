"""Structured failure vocabulary shared by every layer.

1:1 port of ``HarnessError`` from ``packages/llm/llm/src/error.ts`` plus the
tool-specific subclasses of ``packages/core/tools/src/contracts.ts``.
"""

from __future__ import annotations

from typing import Any


class HarnessError(Exception):
    """A structured, routable failure.

    :param message: human-readable failure text.
    :param code: stable machine-routing code.
    :param details: structured facts carried to logs and the client.
    :param cause: the underlying failure, when this one wraps another.
    """

    def __init__(
        self,
        message: str,
        code: str = "UNKNOWN",
        *,
        details: dict[str, Any] | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details or {}
        self.cause = cause

    def to_failure(self) -> dict[str, Any]:
        """Project this failure into the serializable ``LlmFailure`` shape.

        :returns: a JSON-serializable failure record.
        """
        record: dict[str, Any] = {"message": self.message, "code": self.code}
        status = self.details.get("status")
        if isinstance(status, int):
            record["status"] = status
        return record


class ToolNotFoundError(HarnessError):
    """A call named no definition its caller may execute."""

    def __init__(self, tool_name: str, callable_tools: list[str] | None = None) -> None:
        callable_tools = callable_tools or []
        message = f'unknown tool "{tool_name}"'
        if callable_tools:
            message = f'{message}; tools you can call directly: {", ".join(callable_tools)}'
        super().__init__(message, "UNKNOWN_TOOL")


class ToolContextUnavailableError(HarnessError):
    """A tool body lacks context the model cannot supply."""

    def __init__(self, message: str, cause: BaseException | None = None) -> None:
        super().__init__(message, "TOOL_CONTEXT_UNAVAILABLE", cause=cause)


class ToolOutputError(HarnessError):
    """A tool returned a value its declared output rejects."""

    def __init__(self, tool_name: str, violations: list[str]) -> None:
        self.violations = violations
        super().__init__(
            f'tool "{tool_name}" returned invalid output: {"; ".join(violations)}',
            "INVALID_TOOL_OUTPUT",
        )


class ToolCompositionError(HarnessError):
    """A tool name resolved ambiguously, or a registry inclusion cycled."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "INVALID_TOOL_COMPOSITION")


class SessionNotFoundError(HarnessError):
    """The named session does not exist."""

    def __init__(self, session_id: str) -> None:
        super().__init__(f'session "{session_id}" not found', "SESSION_NOT_FOUND", details={"sessionId": session_id})


class SessionFormatError(HarnessError):
    """A stored session cannot be read by this build."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "SESSION_FORMAT_UNSUPPORTED")


TOOL_ABORTED = "ABORTED"
"""Canonical error code for cancellation after a tool body was invoked."""

TOOL_ABORTED_BEFORE_DISPATCH = "ABORTED_BEFORE_DISPATCH"
"""Canonical error code for cancellation before a tool body was invoked."""
