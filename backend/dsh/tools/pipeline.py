"""Tool invocation pipeline: arguments → guard → execute → render → result.

1:1 port of the settlement rules of ``packages/core/tools/src/pipeline.ts`` at the
granularity the port keeps:

* an unknown name fails as ``UNKNOWN_TOOL`` before anything runs;
* unparsable or schema-invalid arguments fail as ``INVALID_ARGS``;
* a guard denial fails as ``GUARD_DENIED`` with the guard's reason;
* cancellation before dispatch fails as ``ABORTED_BEFORE_DISPATCH`` and after the
  body started as ``ABORTED``;
* the returned value is validated against the tool's output contract
  (``INVALID_TOOL_OUTPUT``) and rendered; ``meta`` carries the replayable
  presentation payload;
* a tool failure becomes ``ToolExecutionFailure`` with ``Error: <message>``
  content, so the model always reads a result rather than an exception.

Deviation: there is no Cordis waterfall (``tools/pre-execute``,
``tools/execute``, ``tools/post-execute``), no approval seam, and no batch
scheduler, so the port exposes one ``guard`` hook and one call per ``execute``.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable
from typing import Any, Callable

from ..contracts.errors import TOOL_ABORTED, TOOL_ABORTED_BEFORE_DISPATCH, HarnessError, ToolOutputError
from ..contracts.tools import (
    ToolDefinition,
    ToolErrorInfo,
    ToolExecutionFailure,
    ToolExecutionResult,
    ToolExecutionSuccess,
    ToolFailure,
    ToolRunContext,
)
from ..contracts.messages import TextBlock
from .errors import ToolArgsError
from .registry import ToolRegistry
from .schema import validate_json_schema

__all__ = ["PolicyGate", "ToolPipeline"]

Guard = Callable[[ToolDefinition, Any], str | None]
PolicyGate = Callable[[ToolDefinition, dict[str, Any], ToolRunContext], Awaitable[str | None] | str | None]

DEFAULT_TOOL_TIMEOUT_MS = 120_000
"""Fallback per-call budget when a definition declares none."""


def _info(error: BaseException) -> ToolErrorInfo | None:
    """Project one thrown failure into structured error metadata.

    :param error: the thrown failure.
    :returns: ``{name, code}`` for a coded failure, else ``None``.
    """
    if isinstance(error, HarnessError):
        return ToolErrorInfo(name=type(error).__name__, code=error.code)
    return None


def _message(error: Any) -> str:
    """Read a printable message from any thrown value.

    :param error: the thrown value.
    :returns: a printable diagnostic.
    """
    if isinstance(error, BaseException):
        text = str(error)
        return text or type(error).__name__
    return str(error)


def failure_result(message: str, *, name: str = "Error", code: str = "TOOL_FAILED") -> ToolExecutionFailure:
    """Build the canonical failed execution result.

    :param message: the model-facing diagnostic.
    :param name: error class name recorded in the structured metadata.
    :param code: routable failure code.
    :returns: the failed result with ``Error:`` content the model reads.
    """
    return ToolExecutionFailure(
        error=ToolFailure(message=message, info=ToolErrorInfo(name=name, code=code)),
        content=[TextBlock(text=f"Error: {message}")],
    )


def aborted_result(before_dispatch: bool = False) -> ToolExecutionFailure:
    """Build the canonical cancellation result.

    :param before_dispatch: ``True`` when the tool body never started.
    :returns: the failed result carrying the documented cancellation code.
    """
    label = "tool call aborted before dispatch" if before_dispatch else "tool call aborted"
    return failure_result(
        label,
        name="AbortError",
        code=TOOL_ABORTED_BEFORE_DISPATCH if before_dispatch else TOOL_ABORTED,
    )


class ToolPipeline:
    """Run one model tool call through validation, execution, and rendering."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        cwd: str,
        guard: Guard | None = None,
        policy_gate: PolicyGate | None = None,
        spill_store: Any | None = None,
    ) -> None:
        """Build one pipeline.

        :param registry: the tools this pipeline may dispatch.
        :param cwd: session working directory handed to every tool call.
        :param guard: optional synchronous policy hook; a returned string denies
            the call with that reason, ``None`` admits it.
        :param policy_gate: optional async permission / plan / team gate invoked
            with ``(tool, parsed_args, exec_ctx)`` before tool execution.
        :param spill_store: optional :class:`~dsh.spill.SpillStore` that spills
            oversized text blocks to disk with a canonical notice.
        """
        self._registry = registry
        self._cwd = cwd
        self._guard = guard
        self._policy_gate = policy_gate
        self._spill_store = spill_store

    def set_policy_gate(self, gate: PolicyGate | None) -> None:
        """Attach or replace the async permission/policy gate."""
        self._policy_gate = gate

    @property
    def registry(self) -> ToolRegistry:
        """The registry this pipeline dispatches from.

        :returns: the tool registry.
        """
        return self._registry

    @property
    def cwd(self) -> str:
        """The default working directory handed to calls that supply none.

        :returns: the configured cwd.
        """
        return self._cwd

    @cwd.setter
    def cwd(self, cwd: str) -> None:
        self.set_cwd(cwd)

    def set_cwd(self, cwd: str) -> None:
        """Point later default-cwd calls at another working directory.

        :param cwd: the new default working directory.
        """
        self._cwd = cwd

    async def execute(
        self,
        *,
        call_id: str,
        name: str,
        arguments: str,
        session_id: str,
        root_call_id: str = "",
        signal: asyncio.Event | None = None,
        cwd: str | None = None,
    ) -> ToolExecutionResult:
        """Run one model tool call.

        :param call_id: provider-issued call identity.
        :param name: the called tool name.
        :param arguments: the model's raw JSON argument string.
        :param session_id: the session this call belongs to.
        :param signal: caller cancellation; a set event means cancelled.
        :returns: the settled execution result, never an exception.
        """
        event = signal if signal is not None else asyncio.Event()
        tool = self._registry.resolve(name)
        if tool is None:
            callable_names = ", ".join(self._registry.names())
            message = f'unknown tool "{name}"'
            if callable_names:
                message = f"{message}; tools you can call directly: {callable_names}"
            return failure_result(message, name="ToolNotFoundError", code="UNKNOWN_TOOL")

        if event.is_set():
            return aborted_result(before_dispatch=True)

        try:
            parsed = json.loads(arguments) if arguments.strip() else {}
        except ValueError as error:
            return failure_result(
                f"invalid arguments: arguments is not valid JSON ({error.msg})",
                name="ToolArgsError",
                code="INVALID_ARGS",
            )
        if not isinstance(parsed, dict):
            return failure_result(
                "invalid arguments: arguments must be a JSON object",
                name="ToolArgsError",
                code="INVALID_ARGS",
            )

        violations = validate_json_schema(tool.parameters or {}, parsed)
        if violations:
            denied = ToolArgsError(violations)
            return failure_result(denied.message, name=type(denied).__name__, code=denied.code)

        if self._guard is not None:
            try:
                denial = self._guard(tool, parsed)
            except Exception as error:  # noqa: BLE001 - a throwing guard fails closed
                return failure_result(_message(error), name="GuardError", code="GUARD_FAILED")
            if denial is not None:
                return failure_result(str(denial), name="GuardDenied", code="GUARD_DENIED")

        if event.is_set():
            return aborted_result(before_dispatch=True)

        exec_ctx = ToolRunContext(
            call_id=call_id,
            name=name,
            arguments=parsed,
            signal=event,
            root_call_id=root_call_id,
            session_id=session_id,
            cwd=cwd or self._cwd,
        )

        if self._policy_gate is not None:
            try:
                gate_result = self._policy_gate(tool, parsed, exec_ctx)
                if inspect.isawaitable(gate_result):
                    gate_result = await gate_result
            except asyncio.CancelledError:
                return aborted_result(before_dispatch=True)
            except Exception as error:  # noqa: BLE001 - a throwing policy gate fails closed
                return failure_result(_message(error), name="PermissionError", code="PERMISSION_DENIED")
            if event.is_set():
                return aborted_result(before_dispatch=True)
            if gate_result is not None:
                return failure_result(
                    str(gate_result),
                    name="PermissionDeniedError",
                    code="PERMISSION_DENIED",
                )

        timeout_ms = tool.timeout_ms or DEFAULT_TOOL_TIMEOUT_MS
        try:
            value = await asyncio.wait_for(tool.execute(parsed, exec_ctx), timeout=timeout_ms / 1000)
        except asyncio.TimeoutError:
            return failure_result(
                f'tool "{name}" timed out after {timeout_ms}ms',
                name="TimeoutError",
                code="TIMEOUT",
            )
        except asyncio.CancelledError:
            return aborted_result(before_dispatch=False)
        except Exception as error:  # noqa: BLE001 - every tool failure is a result
            info = _info(error)
            return failure_result(
                _message(error),
                name=info.name if info is not None else type(error).__name__,
                code=info.code if info is not None else "TOOL_FAILED",
            )

        if event.is_set():
            return aborted_result(before_dispatch=False)

        try:
            tool.validate_output(parsed, value)
        except ToolOutputError as error:
            return failure_result(error.message, name=type(error).__name__, code=error.code)

        try:
            content = exec_ctx.rendered_content or tool.render(parsed, value)
        except ToolOutputError as error:
            return failure_result(error.message, name=type(error).__name__, code=error.code)
        except Exception as error:  # noqa: BLE001 - a broken render is an output violation
            message = f'tool "{name}" returned invalid output: output.render failed: {_message(error)}'
            return failure_result(message, name="ToolOutputError", code="INVALID_TOOL_OUTPUT")

        try:
            meta = tool.presentation_meta(parsed, value)
        except Exception as error:  # noqa: BLE001 - a broken projection is an output violation
            message = f'tool "{name}" returned invalid output: output.presentationMeta failed: {_message(error)}'
            return failure_result(message, name="ToolOutputError", code="INVALID_TOOL_OUTPUT")

        # `card` rides the durable meta so a client switches on it directly
        # instead of re-deriving the card from the tool name and arguments.
        if isinstance(meta, dict):
            meta = {"card": tool.result_card, **meta}
        else:
            meta = {"card": tool.result_card, "payload": meta}

        # Match 0.2.2-rc.5 spill-policy: the read tool is explicitly exempt from
        # output spilling so paging through a spilled file never re-spills itself.
        if self._spill_store is not None and content and name != "read":
            spilled_blocks: list[Any] = []
            spilled_paths: list[str] = []
            for idx, block in enumerate(content):
                if isinstance(block, TextBlock):
                    spill_id = call_id if idx == 0 else f"{call_id}-{idx}"
                    outcome = self._spill_store.maybe_spill(session_id, spill_id, block.text)
                    if outcome.spilled:
                        spilled_blocks.append(TextBlock(text=outcome.text))
                        if outcome.path is not None:
                            spilled_paths.append(str(outcome.path))
                        continue
                spilled_blocks.append(block)
            content = spilled_blocks
            if spilled_paths:
                meta = {**meta, "spilled": True, "spillPath": spilled_paths[0]}

        instructions = getattr(exec_ctx.session, "instruction_context", None)
        if instructions and not event.is_set() and name in ("read", "write", "edit"):
            instructions.touch(parsed.get("path") or parsed.get("file_path"), exec_ctx.cwd)
        success = ToolExecutionSuccess(value=value, content=content, meta=meta)
        additional = exec_ctx.deferred_contexts or None
        if additional is not None:
            success.additionalContexts = additional
        if exec_ctx.concludes_turn:
            success.concludesTurn = True
        return success
