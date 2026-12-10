"""Fixed-density heuristic token pricing.

Pure port of ``packages/llm/token-meter/src/estimate.ts``: one estimator shared
by the meter service and by any consumer that must price identical content to
identical numbers. Every constant and rounding step is the TypeScript one, so a
ported session and a TypeScript session agree on pressure.

Character counting matches JavaScript ``String.length`` (UTF-16 code units)
rather than Python ``len`` (code points): an astral character prices as 2 in both
implementations. JSON text is serialized with compact separators and unescaped
non-ASCII so its length matches ``JSON.stringify``; optional fields that
``JSON.stringify`` omits (a ``None`` value, and an image's ``offloaded`` mark)
are omitted here too.
"""

from __future__ import annotations

import json
import math
from typing import Any, Mapping, Sequence

from pydantic import BaseModel

__all__ = [
    "BLOCK_OVERHEAD",
    "CHARS_PER_TOKEN",
    "ROLE_OVERHEAD",
    "estimate_content",
    "estimate_message",
    "estimate_structural_block",
    "estimate_system_message",
    "estimate_tools_tokens",
    "json_length",
    "utf16_length",
]

CHARS_PER_TOKEN = 4
"""Fixed text-density estimate used until exact tokenization is needed."""

BLOCK_OVERHEAD = 4
"""Per-block structural overhead for JSON framing and type tags."""

ROLE_OVERHEAD = 4
"""Role-field framing overhead added to every priced message."""

_JS_WHITESPACE = (
    " \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
"""The exact code-point set JavaScript ``String.prototype.trim`` removes."""


def _jsonable(value: Any) -> Any:
    """Project one value onto the JSON text ``JSON.stringify`` would produce.

    :param value: a content block, tool schema, message, or plain JSON value.
    :returns: plain JSON data; model fields whose value is ``None`` are omitted,
        because JavaScript leaves absent optional properties out of the text.
    """
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(value, Mapping):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def json_length(value: Any) -> int:
    """Measure one value's serialized length the way a JavaScript caller does.

    :param value: any JSON-serializable value, including pydantic models.
    :returns: the number of UTF-16 code units in the compact JSON text.
    """
    text = json.dumps(_jsonable(value), separators=(",", ":"), ensure_ascii=False)
    return utf16_length(text)


def utf16_length(text: str) -> int:
    """Count the UTF-16 code units of one string.

    :param text: the string to measure.
    :returns: ``text.length`` as JavaScript reports it.
    """
    return len(text) + sum(1 for char in text if ord(char) > 0xFFFF)


def _text_of(block: Any, field: str) -> str:
    """Read one text field of a block or block mapping.

    :param block: content block, model or mapping.
    :param field: the field name to read.
    :returns: the field text, or ``""`` when it is absent.
    """
    if isinstance(block, BaseModel):
        value = getattr(block, field, "")
    elif isinstance(block, Mapping):
        value = block.get(field, "")
    else:
        value = ""
    return value if isinstance(value, str) else ""


def _block_type(block: Any) -> str:
    """Read one block's discriminator.

    :param block: content block, model or mapping.
    :returns: the ``type`` tag, or ``""`` when it is absent.
    """
    if isinstance(block, BaseModel):
        value = getattr(block, "type", "")
    elif isinstance(block, Mapping):
        value = block.get("type", "")
    else:
        value = ""
    return value if isinstance(value, str) else ""


def estimate_structural_block(block: Any) -> int:
    """Price one block that has no typed pricing arm.

    Merge-extended blocks and image references keep this conservative structural
    JSON price. An image's ``offloaded`` mark does not change it: route pricing
    owns the placeholder for an offloaded image.

    :param block: block to price without mutation.
    :returns: heuristic tokens for the block's JSON structure.
    """
    data = _jsonable(block)
    if isinstance(data, Mapping) and data.get("type") == "image":
        data = {key: value for key, value in data.items() if key != "offloaded"}
    text = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return BLOCK_OVERHEAD + math.ceil(utf16_length(text) / CHARS_PER_TOKEN)


def estimate_content(blocks: Sequence[Any]) -> int:
    """Price content blocks under the fixed density heuristic.

    :param blocks: content blocks to price without mutation.
    :returns: heuristic tokens including per-block structural overhead.
    """
    tokens = 0
    for block in blocks:
        block_type = _block_type(block)
        if block_type in ("text", "reasoning"):
            tokens += math.ceil(utf16_length(_text_of(block, "text")) / CHARS_PER_TOKEN) + BLOCK_OVERHEAD
        elif block_type == "tool-call":
            tokens += (
                math.ceil(utf16_length(_text_of(block, "name")) / CHARS_PER_TOKEN)
                + math.ceil(utf16_length(_text_of(block, "arguments")) / CHARS_PER_TOKEN)
                + BLOCK_OVERHEAD
            )
        else:
            tokens += estimate_structural_block(block)
    return tokens


def estimate_system_message(message: Any) -> int:
    """Price the rendered system prompt of one ``system/message`` node.

    Adapters serialize the prompt as one plain string, so its price is text
    density plus the blank-line separator between non-empty blocks and role
    framing — no per-block structural overhead.

    :param message: system-role message or message mapping.
    :returns: heuristic system-prompt tokens; 0 for empty content, which is how
        "no system prompt" is logged.
    """
    content = getattr(message, "content", None)
    if content is None and isinstance(message, Mapping):
        content = message.get("content")
    characters = 0
    for block in content or []:
        if _block_type(block) == "text":
            text = _text_of(block, "text").strip(_JS_WHITESPACE)
        else:
            text = json.dumps(_jsonable(block), separators=(",", ":"), ensure_ascii=False)
        if len(text) == 0:
            continue
        if characters > 0:
            characters += 2
        characters += utf16_length(text)
    return 0 if characters == 0 else math.ceil(characters / CHARS_PER_TOKEN) + ROLE_OVERHEAD


def estimate_message(message: Any) -> int:
    """Price one model-visible message.

    :param message: message model or message mapping.
    :returns: content plus role-framing tokens; a system-role message prices as
        :func:`estimate_system_message`.
    """
    role = getattr(message, "role", None)
    if role is None and isinstance(message, Mapping):
        role = message.get("role")
    if role == "system":
        return estimate_system_message(message)
    content = getattr(message, "content", None)
    if content is None and isinstance(message, Mapping):
        content = message.get("content")
    return estimate_content(content or []) + ROLE_OVERHEAD


def estimate_tools_tokens(header: Any) -> int:
    """Price the tool-schema part of one request envelope.

    :param header: logged envelope (model or canonical mapping); ``None`` before
        the first request.
    :returns: heuristic tool-schema tokens; 0 when the envelope is absent or
        carries no tools.
    """
    if header is None:
        return 0
    if isinstance(header, BaseModel):
        tools = getattr(header, "tools", None)
    else:
        tools = header.get("tools")
    if not tools:
        return 0
    return math.ceil(json_length(list(tools)) / CHARS_PER_TOKEN) + BLOCK_OVERHEAD
