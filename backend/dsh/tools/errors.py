"""Tool-layer failure identities.

``ToolArgsError`` and the filesystem codes are the model-facing diagnostics the
TypeScript tools raise (``packages/core/tools/src/schema.ts``,
``packages/fs/fs/src/types.ts``). They are not part of
``dsh.contracts.errors`` — that module owns the shared ``HarnessError``
vocabulary, while these belong to the tool layer.
"""

from __future__ import annotations

from typing import Any

from ..contracts.errors import HarnessError

__all__ = ["FsError", "ToolArgsError"]


class ToolArgsError(HarnessError):
    """The model's arguments violate the tool's declared contract.

    :param violations: individual violations in schema-walk order.
    """

    def __init__(self, violations: list[str]) -> None:
        self.violations = violations
        super().__init__(f"invalid arguments: {'; '.join(violations)}", "INVALID_ARGS")


class FsError(HarnessError):
    """One machine-routable filesystem failure.

    :param message: model-facing diagnostic naming the path and the failure.
    :param code: stable ``FS_*`` code.
    :param cause: the underlying failure, when this one wraps another.
    """

    def __init__(self, message: str, code: str, *, cause: BaseException | None = None, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, code, details=details, cause=cause)
