"""Branded identifier vocabulary.

1:1 port of ``packages/core/session/src/types.ts`` (brand section) and
``packages/llm/llm/src/brand.ts``.

TypeScript brands are compile-time only; Python keeps the runtime admission
rules in the constructor helpers so every boundary (wire, persistence, tool
JSON) validates the same invariants the TS code asserts.
"""

from __future__ import annotations

from typing import NewType

SessionId = NewType("SessionId", str)
"""Identifies one session in the store and its persistence artifacts."""

SessionSeq = NewType("SessionSeq", int)
"""Sequence number of one existing event in a session log."""

SessionLogOffset = NewType("SessionLogOffset", int)
"""A log gap, prefix length, or read offset, which may equal the event count."""

MessageId = NewType("MessageId", str)
"""Stable message identity preserved across every representation boundary."""

ToolCallId = NewType("ToolCallId", str)
"""Provider-issued tool call id correlating a call with its result."""

ProviderRequestId = NewType("ProviderRequestId", str)
"""Opaque provider-issued request identifier used for diagnostics."""

ReasoningEffortId = NewType("ReasoningEffortId", str)
"""Adapter-owned reasoning effort value."""

SESSION_FORMAT_VERSION = 4
"""Current logical session format version stamped into every header."""


def session_id(value: str) -> SessionId:
    """Admit a non-empty string as a :class:`SessionId`.

    :param value: raw session id.
    :returns: the same string typed as a session id.
    :raises TypeError: when the value is empty.
    """
    if not isinstance(value, str) or value == "":
        raise TypeError(f"SessionId must be a non-empty string, got {value!r}")
    return SessionId(value)


def session_seq(value: int) -> SessionSeq:
    """Admit a non-negative integer as a :class:`SessionSeq`.

    :param value: candidate event position.
    :returns: the same number typed as a session sequence.
    :raises TypeError: when the value is negative, non-integral, or a bool.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TypeError(f"SessionSeq must be a non-negative integer, got {value!r}")
    return SessionSeq(value)


def session_log_offset(value: int) -> SessionLogOffset:
    """Admit a non-negative integer as a :class:`SessionLogOffset`.

    :param value: candidate gap or prefix length.
    :returns: the same number typed as a log offset.
    :raises TypeError: when the value is negative, non-integral, or a bool.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TypeError(f"SessionLogOffset must be a non-negative integer, got {value!r}")
    return SessionLogOffset(value)


def message_id(value: str) -> MessageId:
    """Admit a non-empty string as a :class:`MessageId`.

    :param value: raw message id.
    :returns: the same string typed as a message id.
    """
    if not isinstance(value, str) or value == "":
        raise TypeError(f"MessageId must be a non-empty string, got {value!r}")
    return MessageId(value)


def tool_call_id(value: str) -> ToolCallId:
    """Admit a non-empty string as a :class:`ToolCallId`.

    :param value: raw provider call id.
    :returns: the same string typed as a tool call id.
    """
    if not isinstance(value, str) or value == "":
        raise TypeError(f"ToolCallId must be a non-empty string, got {value!r}")
    return ToolCallId(value)
