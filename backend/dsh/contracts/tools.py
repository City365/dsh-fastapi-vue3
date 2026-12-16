"""Tool definition, execution, and presentation vocabulary.

1:1 port of ``packages/core/tools/src/contracts.ts`` and the card vocabulary of
``packages/core/tools/src/presentation.ts``.
"""

from __future__ import annotations

import abc
import asyncio
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field

from .errors import TOOL_ABORTED, TOOL_ABORTED_BEFORE_DISPATCH, ToolOutputError
from .llm import ToolSchema
from .messages import ContentBlock, TextBlock, UserMessage

RUN_CODE_NAME = "run_code"
"""Reserved model-facing program transport name."""

ToolCallKind = Literal["read", "edit", "delete", "move", "search", "execute", "fetch", "other"]
"""Category a UI uses for an icon and treatment."""


class _Open(BaseModel):
    """Base for merge-extensible payloads: unknown fields are preserved."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)


# ---------------------------------------------------------------------------
# Presentation
# ---------------------------------------------------------------------------


class FileLocation(_Open):
    """A file a tool reads or modifies, for UI follow-along."""

    path: str
    line: int | None = None


class FileDiff(_Open):
    """A single-file change a tool is about to make."""

    path: str
    oldText: str | None = None
    newText: str = ""


class GenericCallView(_Open):
    """The default pending-call card."""

    card: Literal["generic"] = "generic"
    title: str
    kind: ToolCallKind | None = None
    rawInput: Any = None
    content: list[ContentBlock] | None = None
    locations: list[FileLocation] | None = None


class TerminalCallView(_Open):
    """A pending call rendered as a terminal card."""

    card: Literal["terminal"] = "terminal"
    title: str
    description: str | None = None
    cwd: str | None = None


class DiffCallView(_Open):
    """A pending call rendered as an inline diff card."""

    card: Literal["diff"] = "diff"
    title: str
    diffs: list[FileDiff] = Field(default_factory=list)
    locations: list[FileLocation] | None = None


class GenericResultView(_Open):
    """The default completed card."""

    card: Literal["generic"] = "generic"
    title: str | None = None
    content: list[ContentBlock] | None = None


class TerminalResultView(_Open):
    """A completed call rendered as terminal output."""

    card: Literal["terminal"] = "terminal"
    output: str = ""
    exitCode: int | None = None


class SearchResultView(_Open):
    """A completed search rendered as matches."""

    card: Literal["search"] = "search"
    matches: list[dict[str, Any]] = Field(default_factory=list)


class ReadResultView(_Open):
    """A completed read rendered as numbered lines."""

    card: Literal["read"] = "read"
    path: str = ""
    lines: list[dict[str, Any]] = Field(default_factory=list)


class WebResultView(_Open):
    """A completed fetch or search rendered as a link card."""

    card: Literal["web"] = "web"
    url: str | None = None
    title: str | None = None
    snippet: str | None = None


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


class ToolResult(_Open):
    """The completed outcome handed to ``present_result``."""

    content: list[ContentBlock] = Field(default_factory=list)
    isError: bool = False
    meta: Any = None


class ToolErrorInfo(_Open):
    """Structured error metadata for a failed tool call."""

    name: str
    code: str
    reason: str | None = None


class ToolFailure(_Open):
    """Canonical failure detail."""

    message: str
    info: ToolErrorInfo | None = None


@dataclass
class ToolRunContext:
    """Runtime context handed to a tool implementation after acceptance.

    :param call_id: provider-issued call identity.
    :param name: resolved tool name.
    :param arguments: parsed arguments.
    :param signal: caller-owned cancellation event.
    :param session_id: session the call belongs to.
    :param cwd: session working directory.
    """

    call_id: str
    name: str
    arguments: Any
    signal: asyncio.Event = field(default_factory=asyncio.Event)
    session_id: str = ""
    cwd: str = ""
    root_call_id: str = ""
    deferred_contexts: list[UserMessage] = field(default_factory=list)
    rendered_content: list[ContentBlock] | None = None
    concludes_turn: bool = False
    sandbox_policy: Any = None
    permissions: Any = None
    session: Any = None

    def defer_context(self, context: UserMessage) -> None:
        """Attach context to this execution's own result.

        :param context: the message the loop appends after the ``tool/result``.
        """
        self.deferred_contexts.append(context)

    def conclude_turn(self) -> None:
        """Mark a successful final result as terminal for the current turn."""
        self.concludes_turn = True

    @property
    def aborted(self) -> bool:
        """Whether the caller cancelled this execution.

        :returns: ``True`` when the cancellation event is set.
        """
        return self.signal.is_set()


class ToolExecutionSuccess(_Open):
    """Successful canonical tool execution, including its model projection."""

    isError: Literal[False] = False
    value: Any = None
    content: list[ContentBlock] = Field(default_factory=list)
    error: None = None
    meta: Any = None
    additionalContexts: list[UserMessage] | None = None
    concludesTurn: Literal[True] | None = None


class ToolExecutionFailure(_Open):
    """Failed canonical tool execution; failures never carry a successful value."""

    isError: Literal[True] = True
    error: ToolFailure
    content: list[ContentBlock] = Field(default_factory=list)
    value: None = None
    meta: Any = None
    additionalContexts: list[UserMessage] | None = None
    concludesTurn: None = None


ToolExecutionResult = Annotated[
    Union[ToolExecutionSuccess, ToolExecutionFailure], Field(discriminator="isError")
]
"""The discriminated, execution-local outcome of one tool call."""


class ToolDefinition(abc.ABC):
    """A registered tool: its schema plus the execution function."""

    name: str = ""
    description: str = ""
    parameters: dict[str, Any] = {"type": "object", "properties": {}}
    defer_loading: bool = False
    timeout_ms: int | None = None
    result_card: str = "generic"
    """Tag the completed call's UI card carries.

    Ports the ``card`` discriminant of ``ToolResultView`` from
    ``packages/core/tools/src/presentation.ts``. The pipeline copies it into
    ``tool/result`` ``meta.card`` so a client renders the durable card without
    re-deriving it from the tool name.
    """

    @abc.abstractmethod
    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        """Run one accepted call and return only its canonical JSON value.

        :param args: losslessly snapshotted, frozen model arguments.
        :param exec_ctx: execution identity and cancellation.
        :returns: the canonical value the tool declares.
        """

    def to_schema(self) -> ToolSchema:
        """Project this definition into the model-facing schema.

        :returns: the projected tool schema.
        """
        schema = ToolSchema(name=self.name, description=self.description, parameters=self.parameters)
        if self.defer_loading:
            schema.deferLoading = True
        return schema

    def render(self, args: Any, value: Any) -> list[ContentBlock]:
        """Project a validated canonical value into model-facing content.

        :param args: parsed arguments.
        :param value: the canonical value returned by :meth:`execute`.
        :returns: content blocks the model reads.
        """
        if isinstance(value, str):
            return [TextBlock(text=value)]
        return [TextBlock(text=_compact_json(value))]

    def presentation_meta(self, args: Any, value: Any) -> Any:
        """Project a replayable presentation payload.

        :param args: parsed arguments.
        :param value: the canonical value returned by :meth:`execute`.
        :returns: JSON-serializable metadata, or ``None``.
        """
        return None

    def present_call(self, args: Any) -> GenericCallView | TerminalCallView | DiffCallView | None:
        """Present the pending state of one call.

        :param args: parsed arguments.
        :returns: a tagged card intent, or ``None`` for the generic fallback.
        """
        return None

    def present_result(
        self, args: Any, result: ToolResult
    ) -> (
        GenericResultView
        | TerminalResultView
        | DiffCallView
        | SearchResultView
        | ReadResultView
        | WebResultView
        | None
    ):
        """Present the completed state of one call.

        :param args: parsed arguments.
        :param result: the durable result projection.
        :returns: a tagged card intent, or ``None`` to render raw content.
        """
        return None

    def is_concurrency_safe(self, args: Any) -> bool:
        """Classify whether this call may run beside sibling calls.

        :param args: parsed arguments.
        :returns: ``True`` only when the call opts into parallel execution.
        """
        return False

    def validate_output(self, args: Any, value: Any) -> None:
        """Enforce the tool's declared output contract.

        :param args: parsed arguments.
        :param value: the canonical value returned by :meth:`execute`.
        :raises ToolOutputError: when the value violates the declaration.
        """
        if value is None:
            raise ToolOutputError(self.name, ["output value is missing"])


def _compact_json(value: Any) -> str:
    """Render a value as compact JSON.

    :param value: any JSON-serializable value.
    :returns: JSON text, or ``str(value)`` when serialization fails.
    """
    import json

    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(value)


__all__ = [
    "DiffCallView",
    "FileDiff",
    "FileLocation",
    "GenericCallView",
    "GenericResultView",
    "RUN_CODE_NAME",
    "ReadResultView",
    "SearchResultView",
    "TOOL_ABORTED",
    "TOOL_ABORTED_BEFORE_DISPATCH",
    "TerminalCallView",
    "TerminalResultView",
    "ToolCallKind",
    "ToolDefinition",
    "ToolErrorInfo",
    "ToolFailure",
    "ToolResult",
    "ToolRunContext",
    "WebResultView",
]
