"""Project the harness tool-schema dialect onto provider JSON Schema.

The harness describes required properties the way its own ``JsonSchemaNode``
dialect does — a ``required: true`` flag *inside* each property — while
OpenAI-compatible providers demand a standard object-level ``required`` array
and reject the flag outright with HTTP 400 ("Invalid schema for function …
true is not of type array").

``packages/llm/llm-deepseek/src/serialize.ts`` owns this projection in the
TypeScript tree; the Python port owns it here so every adapter that speaks the
OpenAI wire format shares one implementation.
"""

from __future__ import annotations

from typing import Any

__all__ = ["to_openai_parameters"]

_SCHEMA_KEYS = ("items", "additionalProperties", "not")
_SCHEMA_LIST_KEYS = ("anyOf", "allOf", "oneOf")


def to_openai_parameters(parameters: Any) -> dict[str, Any]:
    """Convert one parameter schema into provider JSON Schema.

    :param parameters: the harness-dialect schema, or ``None``.
    :returns: a detached schema whose required properties use the standard
        object-level ``required`` array.
    """
    if not isinstance(parameters, dict) or not parameters:
        return {"type": "object", "properties": {}}
    converted = _convert(parameters)
    if not isinstance(converted, dict):
        return {"type": "object", "properties": {}}
    return converted


def _convert(node: Any) -> Any:
    """Recursively rewrite per-property required flags in one schema node.

    :param node: a schema node of any type.
    :returns: the converted node, or the input unchanged when it is not a mapping.
    """
    if isinstance(node, list):
        return [_convert(item) for item in node]
    if not isinstance(node, dict):
        return node

    converted: dict[str, Any] = {
        key: _convert(value) for key, value in node.items() if key != "properties"
    }

    raw_required = node.get("required")
    required = [str(name) for name in raw_required] if isinstance(raw_required, list) else []

    properties = node.get("properties")
    if isinstance(properties, dict):
        converted_properties: dict[str, Any] = {}
        for name, raw in properties.items():
            child = _convert(raw)
            if isinstance(child, dict):
                flag = child.pop("required", None)
                if flag is True:
                    if name not in required:
                        required.append(name)
                elif isinstance(flag, list):
                    # A nested object's own list form stays where it belongs.
                    child["required"] = flag
            converted_properties[name] = child
        converted["properties"] = converted_properties

    for key in _SCHEMA_KEYS + _SCHEMA_LIST_KEYS:
        if key in converted:
            converted[key] = _convert(converted[key])

    if required:
        converted["required"] = required
    return converted