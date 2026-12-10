"""Deterministic session titles.

1:1 port of ``packages/session/session-title/src/normalize.ts``. The shipped
profile configures ``fallbackMaxWords: 5``, ``fallbackMaxBytes: 40`` and
``maxTitleBytes: 80`` (``packages/bundle/base/cordis.patch.yml``); the LLM title
provider is not ported yet, so every session gets the first-prompt fallback.

Deviation: the TypeScript tree also offers ``session-title-first-prompt-llm``
for model-generated titles. This port stops at the deterministic fallback,
which is the value the session list shows before any provider answers.
"""

from __future__ import annotations

import re

__all__ = [
    "TITLE_FALLBACK_MAX_BYTES",
    "TITLE_FALLBACK_MAX_WORDS",
    "TITLE_MAX_BYTES",
    "fallback_session_title",
    "normalize_session_title",
    "truncate_title_utf8",
]

TITLE_FALLBACK_MAX_WORDS = 5
"""Whitespace-delimited word cap for the first-prompt fallback."""

TITLE_FALLBACK_MAX_BYTES = 40
"""UTF-8 byte cap for the first-prompt fallback."""

TITLE_MAX_BYTES = 80
"""UTF-8 byte cap for any accepted title."""

_OSC_SEQUENCE = re.compile(r"(?:\u001B\]|\u009D)(?:(?!\u0007|\u001B\\)[\s\S])*(?:\u0007|\u001B\\|$)")
_CSI_SEQUENCE = re.compile(r"(?:\u001B\[|\u009B)[0-?]*[ -/]*[@-~]")
_ESC_SEQUENCE = re.compile(r"\u001B[@-_]")
_CONTROL_CHARACTER = re.compile(r"[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F-\u009F]")
_DIRECTIONAL_CONTROL = re.compile(r"[\u200B\u200E\u200F\u202A-\u202E\u2060-\u2064\u2066-\u206F\uFEFF]")
_WHITESPACE = re.compile(r"\s+")
_SPACE = re.compile(" ")


def _assert_positive(name: str, value: int) -> None:
    """Reject an invalid public text limit.

    :param name: limit name used in the failure message.
    :param value: candidate limit.
    :raises ValueError: when the limit is not a positive integer.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


def _clean(text: str) -> str:
    """Remove controls and produce one trimmed, whitespace-normalized line.

    :param text: untrusted title text.
    :returns: terminal-safe single-line text.
    """
    cleaned = _OSC_SEQUENCE.sub("", text)
    cleaned = _CSI_SEQUENCE.sub("", cleaned)
    cleaned = _ESC_SEQUENCE.sub("", cleaned)
    cleaned = _CONTROL_CHARACTER.sub("", cleaned)
    cleaned = _DIRECTIONAL_CONTROL.sub("", cleaned)
    return _WHITESPACE.sub(" ", cleaned).strip()


def truncate_title_utf8(text: str, max_bytes: int) -> str:
    """Truncate text to a UTF-8 byte budget without splitting a code point.

    :param text: normalized title text.
    :param max_bytes: positive UTF-8 byte budget.
    :returns: the longest leading code-point prefix within the budget.
    """
    _assert_positive("max_bytes", max_bytes)
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    used = 0
    kept: list[str] = []
    for character in text:
        size = len(character.encode("utf-8"))
        if used + size > max_bytes:
            break
        kept.append(character)
        used += size
    return "".join(kept)


def normalize_session_title(text: str, max_bytes: int = TITLE_MAX_BYTES) -> str:
    """Normalize one accepted title and enforce its byte budget.

    :param text: untrusted title text.
    :param max_bytes: positive maximum encoded size.
    :returns: a terminal-safe one-line title, possibly empty after sanitization.
    """
    return truncate_title_utf8(_clean(text), max_bytes).rstrip()


def fallback_session_title(
    text: str,
    max_words: int = TITLE_FALLBACK_MAX_WORDS,
    max_bytes: int = TITLE_FALLBACK_MAX_BYTES,
) -> str:
    """Derive the deterministic first-prompt fallback.

    :param text: text from the first eligible human message.
    :param max_words: positive whitespace-delimited word cap.
    :param max_bytes: positive UTF-8 byte cap.
    :returns: the normalized leading words within both limits.
    """
    _assert_positive("max_words", max_words)
    _assert_positive("max_bytes", max_bytes)
    words = [word for word in _SPACE.split(_clean(text)) if word][:max_words]
    return truncate_title_utf8(" ".join(words), max_bytes).rstrip()


_BREAK_AFTER = "，,。.、！!？?；;：:）)」』】"
"""Characters a readable cut may follow, so a title never stops mid-phrase."""


def smart_title(text: str, max_bytes: int = TITLE_FALLBACK_MAX_BYTES) -> str:
    """Derive a title that stops at a readable boundary and marks the cut.

    :param text: untrusted prompt text.
    :param max_bytes: positive UTF-8 byte budget for the title itself.
    :returns: a one-line title, with ``…`` when the prompt did not fit.
    """
    _assert_positive("max_bytes", max_bytes)
    cleaned = _clean(text)
    if not cleaned:
        return ""
    if len(cleaned.encode("utf-8")) <= max_bytes:
        return cleaned
    # Leave room for the ellipsis inside the byte budget.
    budget = max(max_bytes - len("…".encode("utf-8")), 1)
    head = truncate_title_utf8(cleaned, budget)
    cut = max((index for index, char in enumerate(head) if char in _BREAK_AFTER), default=-1)
    if cut >= 0 and len(head[: cut + 1].encode("utf-8")) >= budget * 0.6:
        head = head[: cut + 1]
    else:
        space = head.rfind(" ")
        if space >= 0:
            head = head[:space]
    return f"{head.rstrip('，,、；;：: ')}…"
