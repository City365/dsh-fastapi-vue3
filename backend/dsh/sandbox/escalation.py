"""Shared sandbox escalation vocabulary, validation, and approval choreography.

1:1 Python port of ``packages/sandbox/sandbox/src/escalation.ts`` and
``packages/fs/tool-fs/src/sandbox.ts``.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from dsh.contracts.errors import HarnessError
from dsh.contracts.events import SandboxMode

from .permissions import PermissionManager
from .roots import SandboxExecutionPolicy

SANDBOX_ESCALATION_ERROR_CODES: tuple[str, ...] = (
    "SANDBOX_ESCALATION_INVALID_ARGUMENT",
    "SANDBOX_ESCALATION_UNAVAILABLE",
    "SANDBOX_ESCALATION_REJECTED",
    "SANDBOX_ESCALATION_CANCELLED",
)

SandboxEscalationErrorCode = Literal[
    "SANDBOX_ESCALATION_INVALID_ARGUMENT",
    "SANDBOX_ESCALATION_UNAVAILABLE",
    "SANDBOX_ESCALATION_REJECTED",
    "SANDBOX_ESCALATION_CANCELLED",
]

WIDER_MODES: dict[str, tuple[SandboxMode, ...]] = {
    "read-only": ("workspace-write", "danger-full-access"),
    "workspace-write": ("danger-full-access",),
}

ESCALATION_TARGETS: tuple[SandboxMode, ...] = ("workspace-write", "danger-full-access")


class SandboxEscalationError(HarnessError):
    """A ``sandbox_permissions`` request that did not produce a grant; nothing executed."""

    def __init__(self, message: str, code: SandboxEscalationErrorCode) -> None:
        super().__init__(message, code)


def validate_escalation_args(
    sandbox_permissions: Any,
    justification: Any,
) -> None:
    """Validate pairing and non-blank justification for escalation fields."""
    if sandbox_permissions is not None and not isinstance(sandbox_permissions, str):
        raise SandboxEscalationError(
            "invalid escalation: sandbox_permissions must be a string",
            "SANDBOX_ESCALATION_INVALID_ARGUMENT",
        )
    if justification is not None and not isinstance(justification, str):
        raise SandboxEscalationError(
            "invalid escalation: justification must be a string",
            "SANDBOX_ESCALATION_INVALID_ARGUMENT",
        )
    if sandbox_permissions is not None and justification is None:
        raise SandboxEscalationError(
            "invalid escalation: sandbox_permissions requires a justification",
            "SANDBOX_ESCALATION_INVALID_ARGUMENT",
        )
    if justification is not None and sandbox_permissions is None:
        raise SandboxEscalationError(
            "invalid escalation: justification is only valid together with sandbox_permissions",
            "SANDBOX_ESCALATION_INVALID_ARGUMENT",
        )
    if justification is not None and justification.strip() == "":
        raise SandboxEscalationError(
            "invalid justification: expected a non-empty sentence",
            "SANDBOX_ESCALATION_INVALID_ARGUMENT",
        )


def sandbox_denial_marker(mode: SandboxMode) -> str:
    """Return the exact model-facing sandbox denial marker line."""
    return f"[sandbox: file access denied under {mode} mode]"


def escalation_hint_marker(subject: str) -> str:
    """Return the exact same-turn escalation hint marker line."""
    return (
        f"[sandbox: escalation available — retry this exact {subject} once with "
        "sandbox_permissions (the narrowest wider mode that suffices) + justification; "
        "the approval prompt asks the user]"
    )


def sandbox_permissions_description(subject: str) -> str:
    """Return the parameter description for ``sandbox_permissions``."""
    return (
        f"The narrowest wider sandbox mode for a one-shot retry of the exact {subject} "
        "the sandbox just denied; the retry asks the user for approval."
    )


def escalation_schema_fields(subject: str) -> dict[str, Any]:
    """Return JSON-schema property specs for ``sandbox_permissions`` and ``justification``."""
    return {
        "sandbox_permissions": {
            "type": "string",
            "enum": list(ESCALATION_TARGETS),
            "description": sandbox_permissions_description(subject),
        },
        "justification": {
            "type": "string",
            "description": (
                "Required with sandbox_permissions: one sentence for the user explaining "
                f"why this exact {subject} needs the wider access. "
                "Use the language of the user's current request."
            ),
        },
    }


async def approve_escalation(
    *,
    requested_mode: str,
    justification: str,
    effective_mode: SandboxMode,
    subject: str,
    permissions: PermissionManager | None,
    session_id: str,
    call_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    signal: asyncio.Event | None = None,
    session: Any | None = None,
) -> SandboxMode:
    """Resolve a ``sandbox_permissions`` widening request before execution.

    Mirrors ``approveEscalation()`` in ``packages/sandbox/sandbox/src/escalation.ts``.
    """
    if requested_mode == effective_mode or effective_mode in WIDER_MODES.get(requested_mode, ()):
        return effective_mode
    if requested_mode not in WIDER_MODES.get(effective_mode, ()):
        raise SandboxEscalationError(
            f'unsupported sandbox escalation from "{effective_mode}" to "{requested_mode}"',
            "SANDBOX_ESCALATION_INVALID_ARGUMENT",
        )
    if permissions is None:
        raise SandboxEscalationError(
            f'sandbox escalation to "{requested_mode}" requires approval, but no approval service is composed',
            "SANDBOX_ESCALATION_UNAVAILABLE",
        )
    decision = await permissions.request_approval(
        session_id,
        call_id,
        tool_name,
        arguments,
        reason=f"escalate sandbox to {requested_mode}: {justification}",
        session=session,
        signal=signal,
    )
    outcome = decision.outcome
    if outcome == "allowed-once":
        return requested_mode  # type: ignore[return-value]
    if outcome == "rejected":
        note = (decision.note or "").strip()
        suffix = f" ({note})" if note else ""
        raise SandboxEscalationError(
            f'the user rejected escalating this {subject} to "{requested_mode}"{suffix}; '
            "it stays denied, so stop and explain instead of working around it",
            "SANDBOX_ESCALATION_REJECTED",
        )
    if outcome == "cancelled":
        if signal is not None and signal.is_set():
            raise asyncio.CancelledError()
        raise SandboxEscalationError(
            f'the approval request to escalate this {subject} to "{requested_mode}" was cancelled',
            "SANDBOX_ESCALATION_CANCELLED",
        )
    raise SandboxEscalationError(
        f'sandbox escalation to "{requested_mode}" requires approval, but no approval channel is available',
        "SANDBOX_ESCALATION_UNAVAILABLE",
    )


async def resolve_tool_sandbox_policy(
    tool_name: str,
    args: dict[str, Any],
    exec_ctx: Any,
    *,
    subject: str = "operation",
) -> SandboxExecutionPolicy:
    """Resolve the per-call sandbox policy for one tool invocation, approving escalations.

    Mirrors ``FsSandboxController.resolvePolicy`` and ``tool-pwsh`` escalation resolution.
    """
    standing: SandboxExecutionPolicy | None = getattr(exec_ctx, "sandbox_policy", None)
    if standing is None:
        workspace_root = str(getattr(exec_ctx, "cwd", None) or ".")
        standing = SandboxExecutionPolicy(
            mode="workspace-write",
            workspace_root=workspace_root,
            session_id=str(getattr(exec_ctx, "session_id", "") or "") or None,
        )

    raw_mode = args.get("sandbox_permissions")
    raw_just = args.get("justification")
    if standing.directory_access is not None and raw_mode is not None:
        raise SandboxEscalationError(
            "员工目录权限不能通过工具调用扩大", "SANDBOX_ESCALATION_INVALID_ARGUMENT"
        )

    # Repeating the standing mode needs no approval; blank justification without mode is ignored.
    if raw_mode is not None and raw_mode == standing.mode:
        return standing
    justification = None if (raw_mode is None and isinstance(raw_just, str) and raw_just.strip() == "") else raw_just
    validate_escalation_args(raw_mode, justification)
    if raw_mode is None or justification is None:
        return standing

    approved_mode = await approve_escalation(
        requested_mode=raw_mode,
        justification=justification,
        effective_mode=standing.mode,
        subject=subject,
        permissions=getattr(exec_ctx, "permissions", None),
        session_id=str(getattr(exec_ctx, "session_id", "") or ""),
        call_id=str(getattr(exec_ctx, "call_id", "") or ""),
        tool_name=tool_name,
        arguments=args,
        signal=getattr(exec_ctx, "signal", None),
        session=getattr(exec_ctx, "session", None),
    )
    return SandboxExecutionPolicy(
        mode=approved_mode,
        workspace_root=standing.workspace_root,
        additional_writable_roots=standing.additional_writable_roots,
        session_id=standing.session_id,
        allowed_exact_paths=standing.allowed_exact_paths,
    )


def map_fs_sandbox_error(
    error: Exception,
    policy: SandboxExecutionPolicy | None,
) -> Exception:
    """Map ``FS_SANDBOX_DENIED`` into the model-facing marker + escalation hint.

    Mirrors ``FsSandboxController.mapError`` in ``packages/fs/tool-fs/src/sandbox.ts``.
    """
    from dsh.tools.errors import FsError

    if not isinstance(error, FsError) or error.code != "FS_SANDBOX_DENIED":
        return error
    if policy is not None and policy.directory_access is not None:
        return error
    mode: SandboxMode = policy.mode if policy is not None else "workspace-write"
    return FsError(
        f"{sandbox_denial_marker(mode)}\n{escalation_hint_marker('operation')}",
        "FS_SANDBOX_DENIED",
        cause=error,
    )


__all__ = [
    "ESCALATION_TARGETS",
    "SANDBOX_ESCALATION_ERROR_CODES",
    "SandboxEscalationError",
    "SandboxEscalationErrorCode",
    "WIDER_MODES",
    "approve_escalation",
    "escalation_hint_marker",
    "escalation_schema_fields",
    "map_fs_sandbox_error",
    "resolve_tool_sandbox_policy",
    "sandbox_denial_marker",
    "sandbox_permissions_description",
    "validate_escalation_args",
]
