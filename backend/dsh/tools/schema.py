"""Compact JSON-schema validation for tool arguments.

The TypeScript pipeline validates model arguments against ``ParameterSchemaSpec``
(``packages/core/tools/src/json-schema.ts``, ~26 KB handling the whole JSON
Schema dialect). This port keeps the subset the tool schemas actually use —
``type``, ``required``, ``properties``, ``items``, ``enum``, ``const``,
``additionalProperties``, ``oneOf``/``anyOf`` — and reports violations in
schema-walk order so a model can fix its call.

Deviation: unsupported keywords (``patternProperties``, ``$ref``, numeric
bounds, string formats) are ignored rather than rejected, because no ported tool
declares them.
"""

from __future__ import annotations

from typing import Any

__all__ = ["validate_json_schema"]

_TYPE_CHECKS = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "boolean": lambda value: isinstance(value, bool),
    "null": lambda value: value is None,
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
}


def _type_matches(value: Any, expected: str) -> bool:
    """Whether one value satisfies one JSON type name.

    :param value: parsed JSON value.
    :param expected: JSON Schema type name.
    :returns: ``True`` when the value has that type.
    """
    check = _TYPE_CHECKS.get(expected)
    return True if check is None else check(value)


def validate_json_schema(schema: dict[str, Any], value: Any, path: str = "") -> list[str]:
    """Validate one value against a JSON-schema subset.

    :param schema: the declaring schema (a JSON-schema object).
    :param value: the parsed JSON value to check.
    :param path: property path used to prefix violations; the root is ``""``.
    :returns: human-readable violations, empty when the value is accepted.
    """
    violations: list[str] = []
    label = path or "value"

    if not isinstance(schema, dict):
        return violations

    expected = schema.get("type")
    if isinstance(expected, str) and not _type_matches(value, expected):
        return [f"{label} must be of type {expected}"]
    if isinstance(expected, list) and not any(_type_matches(value, name) for name in expected):
        return [f"{label} must be one of the types {', '.join(str(name) for name in expected)}"]

    if "const" in schema and value != schema["const"]:
        return [f"{label} must equal {schema['const']!r}"]
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        return [f"{label} must be one of {', '.join(repr(entry) for entry in enum)}"]

    alternatives = schema.get("oneOf") or schema.get("anyOf")
    if isinstance(alternatives, list) and alternatives:
        matched = any(not validate_json_schema(option, value, path) for option in alternatives)
        if not matched:
            violations.append(f"{label} must match one of the declared alternatives")
        # An alternative that matched is authoritative: the branch's own object
        # checks already ran, so the outer object rules would double-report.
        return violations

    properties = schema.get("properties")
    required = schema.get("required")
    required_names: list[str] = []
    if isinstance(required, list):
        required_names = [str(name) for name in required]
    elif isinstance(properties, dict):
        # The ported schemas mark requiredness with `required: true` per property,
        # the ParameterSchemaSpec form the TypeScript tools declare.
        required_names = [name for name, spec in properties.items() if isinstance(spec, dict) and spec.get("required") is True]

    if isinstance(properties, dict):
        if not isinstance(value, dict):
            if required_names:
                violations.append(f"{label} must be an object")
            return violations
        child = path
        for name in required_names:
            if name not in value:
                violations.append(f"{child}{name} is required" if child == "" else f"{child}.{name} is required")
        for name, item in value.items():
            spec = properties.get(name)
            if not isinstance(spec, dict):
                if schema.get("additionalProperties") is False:
                    violations.append(f"{child}{name} is not an allowed property" if child == "" else f"{child}.{name} is not an allowed property")
                continue
            violations.extend(validate_json_schema(spec, item, f"{child}.{name}" if child else name))
        return violations

    items = schema.get("items")
    if isinstance(items, dict) and isinstance(value, list):
        for index, entry in enumerate(value):
            violations.extend(validate_json_schema(items, entry, f"{label}[{index}]"))
    return violations
