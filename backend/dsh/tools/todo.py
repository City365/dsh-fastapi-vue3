"""Model-facing whole-list todo replacement.

Counterpart of ``packages/todo/tool-todo/src/index.ts``: each call replaces the
complete list, validates trimmed unique content, and reports per-status counts.

Deviation: the TypeScript tool appends a ``todo/write`` session event through
``exec.agent.session``. The port hands the owning loop an ``on_write`` sink
instead, because a tool has no Agent in this composition; without a sink the call
still validates and reports counts, so a keyless smoke run keeps working.
"""

from __future__ import annotations

from typing import Any, Callable

from ..contracts.errors import ToolOutputError
from ..contracts.messages import TextBlock
from ..contracts.tools import GenericCallView, ToolDefinition, ToolRunContext
from .errors import ToolArgsError
from .schema import validate_json_schema

__all__ = ["STATUSES", "TODO_TITLE", "TodoWriteTool"]

STATUSES = ("pending", "in_progress", "completed")
"""The valid todo statuses."""

TODO_TITLE = "Update todo list"
"""Card title shared by the pending-call and result-card projections."""

DESCRIPTION_HEAD = (
    "Record and update a task list to plan multi-step work and show progress; skip it for trivial "
    "single-step tasks. Add one todo per concrete step before you start. "
)
DESCRIPTION_PARALLEL = (
    "While work remains, keep the todos being worked on `in_progress`, several only when work runs in parallel. "
)
DESCRIPTION_SINGLE = "While work remains, keep exactly one todo `in_progress`. "
DESCRIPTION_TAIL = "Mark each todo `completed` as soon as it is done."


def describe(allow_parallel: bool) -> str:
    """Compose the model-facing description for one activation.

    :param allow_parallel: whether several todos may be ``in_progress`` at once.
    :returns: the composed tool description.
    """
    return DESCRIPTION_HEAD + (DESCRIPTION_PARALLEL if allow_parallel else DESCRIPTION_SINGLE) + DESCRIPTION_TAIL


class TodoWriteTool(ToolDefinition):
    """Replace the session's todo list."""

    result_card = "generic"
    name = "todo_write"

    def __init__(
        self,
        *,
        allow_parallel_in_progress: bool = False,
        on_write: Callable[[list[dict[str, str]]], None] | None = None,
    ) -> None:
        """Build one todo tool.

        :param allow_parallel_in_progress: whether more than one item may be
            ``in_progress``; off keeps the single-active discipline.
        :param on_write: sink receiving the accepted list, so the loop can append
            its ``todo/write`` session event.
        """
        self._allow_parallel = allow_parallel_in_progress
        self._on_write = on_write
        self.description = describe(allow_parallel_in_progress)
        self.parameters = {
            "type": "object",
            "properties": {
                "todos": {
                    "type": "array",
                    "required": True,
                    "description": "The COMPLETE task list, replacing any previous list.",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "content": {
                                "type": "string",
                                "required": True,
                                "description": "What the task is — a short imperative line.",
                            },
                            "status": {
                                "type": "string",
                                "required": True,
                                "enum": list(STATUSES),
                                "description": "pending (not started) | in_progress (now) | completed (done).",
                            },
                        },
                    },
                }
            },
            "additionalProperties": False,
        }

    def _to_list(self, raw: Any) -> list[dict[str, str]]:
        """Validate and normalize the model's list.

        :param raw: the schema-validated ``todos`` array.
        :returns: the canonical list.
        :raises ToolArgsError: for blank or duplicate content, or too many active items.
        """
        if not isinstance(raw, list):
            raise ToolArgsError(["todos must be an array"])
        todos: list[dict[str, str]] = []
        seen: set[str] = set()
        active = 0
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ToolArgsError([f"todos[{index}] must be an object"])
            content = str(item.get("content") or "").strip()
            status = item.get("status")
            if content == "":
                raise ToolArgsError([f"todos[{index}].content must be a non-empty string"])
            if content in seen:
                raise ToolArgsError([f"todos[{index}].content duplicates {content!r}"])
            if status not in STATUSES:
                raise ToolArgsError([f'todos[{index}].status must be one of {", ".join(STATUSES)}'])
            seen.add(content)
            if status == "in_progress":
                active += 1
            todos.append({"content": content, "status": str(status)})
        if not self._allow_parallel and active > 1:
            raise ToolArgsError([f"at most one task may be in_progress (got {active})"])
        return todos

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> Any:
        """Validate the list, publish it, and report the counts.

        :param args: validated ``todos`` argument.
        :param exec_ctx: execution identity and cancellation.
        :returns: ``{todos, counts}``.
        """
        todos = self._to_list(args.get("todos"))
        if self._on_write is not None:
            self._on_write(todos)
        counts = {
            "pending": sum(1 for todo in todos if todo["status"] == "pending"),
            "inProgress": sum(1 for todo in todos if todo["status"] == "in_progress"),
            "completed": sum(1 for todo in todos if todo["status"] == "completed"),
        }
        return {"todos": todos, "counts": counts}

    def render(self, args: Any, value: Any) -> list[Any]:
        """Render the updated counts for the model.

        :param args: parsed arguments.
        :param value: the canonical todo value.
        :returns: one text block.
        """
        counts = value.get("counts") or {}
        return [
            TextBlock(
                text=(
                    f"Updated todo list: {counts.get('pending', 0)} pending, "
                    f"{counts.get('inProgress', 0)} in progress, {counts.get('completed', 0)} completed."
                )
            )
        ]

    def presentation_meta(self, args: Any, value: Any) -> Any:
        """Project the replayable todo card payload.

        The todo list has no dedicated card view in
        :mod:`dsh.contracts.tools`, so the card is the explicit generic
        discriminator with a fixed title and the ``other`` kind — the same
        pending-call intent :meth:`present_call` produces.

        :param args: parsed arguments.
        :param value: the canonical todo value.
        :returns: ``{card, title, kind, todos, counts}``.
        """
        return {
            "card": "generic",
            "title": TODO_TITLE,
            "kind": "other",
            "todos": value.get("todos"),
            "counts": value.get("counts"),
        }

    def validate_output(self, args: Any, value: Any) -> None:
        """Enforce the declared todo output contract.

        :param args: parsed arguments.
        :param value: the canonical todo value.
        :raises ToolOutputError: when the value does not satisfy the declaration.
        """
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["todos", "counts"],
            "properties": {
                "todos": {"type": "array", "items": self.parameters["properties"]["todos"]["items"]},
                "counts": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["pending", "inProgress", "completed"],
                    "properties": {
                        "pending": {"type": "integer"},
                        "inProgress": {"type": "integer"},
                        "completed": {"type": "integer"},
                    },
                },
            },
        }
        violations = validate_json_schema(schema, value)
        if violations:
            raise ToolOutputError(self.name, violations)

    def present_call(self, args: Any) -> GenericCallView:
        """Present the pending call.

        :param args: parsed arguments.
        :returns: the generic card intent.
        """
        return GenericCallView(title=TODO_TITLE, kind="other", rawInput=args.get("todos"))


TOOLS: list[ToolDefinition] = [TodoWriteTool()]
"""Module-level defaults registered by :data:`dsh.tools.TOOLS`."""


def create_tools(**options: Any) -> list[ToolDefinition]:
    """Build one todo tool.

    :param options: keyword arguments for :class:`TodoWriteTool`.
    :returns: a one-element tool list.
    """
    return [TodoWriteTool(**options)]
