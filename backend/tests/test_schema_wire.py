"""Provider JSON Schema projection checks.

A real DeepSeek call rejected the harness dialect with HTTP 400
(``Invalid schema for function 'bash': at '/properties/description/required':
true is not of type "array"``), so this projection is pinned by tests rather
than by inspection.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dsh.llm.schema_wire import to_openai_parameters  # noqa: E402

BASH_LIKE = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "required": True, "description": "command"},
        "description": {"type": "string", "required": True, "description": "why"},
        "timeout_ms": {"type": "number", "description": "budget"},
    },
    "additionalProperties": False,
}


def test_required_flags_become_an_object_level_array() -> None:
    """Per-property ``required: true`` moves to the object's ``required`` list."""
    converted = to_openai_parameters(BASH_LIKE)
    assert converted["required"] == ["command", "description"]
    assert "required" not in converted["properties"]["command"]
    assert "required" not in converted["properties"]["description"]
    assert "required" not in converted["properties"]["timeout_ms"]
    assert converted["additionalProperties"] is False
    assert converted["properties"]["timeout_ms"]["type"] == "number"


def test_conversion_does_not_mutate_the_input() -> None:
    """The declared schema keeps its harness dialect for the login plane."""
    to_openai_parameters(BASH_LIKE)
    assert BASH_LIKE["properties"]["command"]["required"] is True


def test_nested_items_and_unions_are_converted() -> None:
    """Arrays of objects and unions carry required flags at every depth."""
    schema = {
        "type": "object",
        "properties": {
            "todos": {
                "type": "array",
                "required": True,
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string", "required": True},
                        "status": {"type": "string", "enum": ["pending", "in_progress", "completed"], "required": True},
                    },
                },
            },
            "choice": {"anyOf": [{"type": "object", "properties": {"a": {"type": "string", "required": True}}}]},
        },
    }
    converted = to_openai_parameters(schema)
    assert converted["required"] == ["todos"]
    items = converted["properties"]["todos"]["items"]
    assert items["required"] == ["content", "status"]
    nested = converted["properties"]["choice"]["anyOf"][0]
    assert nested["required"] == ["a"]


def test_empty_schema_gets_an_object_shape() -> None:
    """A missing or empty declaration still produces a valid parameters object."""
    assert to_openai_parameters(None) == {"type": "object", "properties": {}}
    assert to_openai_parameters({}) == {"type": "object", "properties": {}}
