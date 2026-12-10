"""Model-generated session titles.

Ports the shape of ``packages/session/session-title-first-prompt-llm`` (one call,
first human message only) and the shared executor rules of
``packages/session/session-title-llm``: a text-only answer is the only accepted
outcome, the first non-empty line wins, and a model that answers with a tool call
or hits the output ceiling fails the attempt.

Deviation: the TypeScript tree splits the shared executor (``session-title-llm``)
from the provider (``session-title-first-prompt-llm``) and registers the provider
in the ``sessionTitle`` registry. This port keeps one class that the server
assembles directly, because the transport owns the only caller.

Deviation: a failed attempt returns ``None`` instead of throwing. The caller then
falls back to :func:`dsh.session.title.fallback_session_title`, so a slow or
unconfigured model can never block session creation.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from dsh.contracts import GenerateOptions, TextBlock, create_user_message
from dsh.session.title import TITLE_MAX_BYTES, normalize_session_title

logger = logging.getLogger("dsh.server")

__all__ = [
    "LlmTitleProvider",
    "TITLE_MAX_CHARS",
    "TITLE_SYSTEM_PROMPT",
]

TITLE_MAX_CHARS = 40
"""Upper bound on the accepted title, in characters rather than UTF-8 bytes."""

TITLE_SYSTEM_PROMPT = (
    "Create a concise title for an AI coding-assistant session from the supplied human messages.\n"
    "Return only the title itself: one line, plain text, no quotes, no trailing period, "
    "no prefix, no explanation, no Markdown, no code, no terminal control codes.\n"
    "Use the language of the messages.\n"
    f"Keep it within {TITLE_MAX_CHARS} characters.\n"
    "If the messages give little to name, still return a short best-effort title."
)
"""System instruction for one title call."""

_EMPHASIS_WRAPPER = re.compile(r"^(?P<marker>\*{1,3})(?P<inner>\S(?:.*\S)?)(?P=marker)$", re.DOTALL)
"""A whole line wrapped in asterisk emphasis, such as ``**Title**``."""

_WRAPPING_QUOTES = (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"), ("「", "」"), ("『", "』"))
"""Quote pairs a model may add despite the instruction to omit them."""

_TRAILING_PERIODS = ("。", "．", ".", "！", "!", "？", "?")
"""Sentence punctuation stripped from the end of a title."""


def frame_messages(text: str) -> str:
    """Frame one human prompt as JSON so user text cannot forge structure.

    :param text: the first human message text.
    :returns: the framed user input for the title call.
    """
    payload = [{"role": "user", "text": text}]
    return f"Generate the session title from this JSON array of human messages:\n{json.dumps(payload, ensure_ascii=False)}"


def title_from_output(text: str) -> str:
    """Read the title a model produced from its raw text output.

    Models that ignore the one-line instruction put the title first and their
    commentary after it, so the first non-empty line wins.

    :param text: concatenated text output of the title call.
    :returns: one candidate line, still uncleaned.
    """
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        match = _EMPHASIS_WRAPPER.match(candidate)
        if match is not None:
            inner = match.group("inner")
            marker = match.group("marker")
            if marker not in inner:
                candidate = inner
        return candidate
    return ""


def clean_title(text: str, *, max_chars: int = TITLE_MAX_CHARS) -> str:
    """Normalize one candidate title for display and the header record.

    :param text: candidate title text, possibly carrying quotes or a period.
    :param max_chars: positive character budget applied before normalization.
    :returns: a terminal-safe one-line title, possibly empty.
    """
    candidate = text.strip()
    for opening, closing in _WRAPPING_QUOTES:
        if len(candidate) >= 2 and candidate.startswith(opening) and candidate.endswith(closing):
            candidate = candidate[len(opening) : -len(closing)].strip()
            break
    candidate = candidate.rstrip("".join(_TRAILING_PERIODS)).strip()
    if max_chars > 0:
        candidate = candidate[:max_chars]
    # The byte budget is four times the character budget so the character limit,
    # not the UTF-8 encoding width, decides the length of a CJK title.
    byte_budget = max(TITLE_MAX_BYTES, max_chars * 4)
    return normalize_session_title(candidate, byte_budget)


class LlmTitleProvider:
    """One model call producing a session title from the first human message.

    :param runtime: the assembled LLM runtime.
    :param provider: provider route used for the title call.
    :param model: model id used for the title call.
    :param max_tokens: output-token ceiling for the single call.
    :param max_chars: character budget for the accepted title.
    """

    def __init__(
        self,
        runtime: Any,
        *,
        provider: str,
        model: str,
        max_tokens: int = 32,
        max_chars: int = TITLE_MAX_CHARS,
    ) -> None:
        self.runtime = runtime
        self.provider = provider
        self.model = model
        self.max_tokens = max_tokens
        self.max_chars = max_chars

    async def generate(self, session: Any, first_user_text: str) -> str | None:
        """Ask the model for one title.

        :param session: session being titled, used for the request identity.
        :param first_user_text: text of the first eligible human message.
        :returns: the cleaned title, or ``None`` when the attempt failed or produced nothing.
        """
        if not first_user_text.strip():
            return None
        options = GenerateOptions(
            provider=self.provider,
            model=self.model,
            messages=[create_user_message([TextBlock(text=frame_messages(first_user_text))])],
            system=TITLE_SYSTEM_PROMPT,
            maxTokens=self.max_tokens,
            sessionId=getattr(session, "id", None),
            purpose="title",
        )
        parts: list[str] = []
        finish_kind: str | None = None
        try:
            async for chunk in self.runtime.stream(options):
                kind = getattr(chunk, "type", None)
                if kind == "text-delta":
                    parts.append(getattr(chunk, "text", ""))
                elif kind == "finish":
                    finish_kind = getattr(getattr(chunk, "reason", None), "kind", None)
        except Exception as error:  # noqa: BLE001 - a title is best-effort, never fatal
            logger.warning(
                "title generation failed for session %s: %s", getattr(session, "id", "?"), error
            )
            return None
        if finish_kind != "stop":
            logger.info(
                "title generation for session %s ended with %r; keeping the deterministic title",
                getattr(session, "id", "?"),
                finish_kind,
            )
            return None
        title = clean_title(title_from_output("".join(parts)), max_chars=self.max_chars)
        return title or None
