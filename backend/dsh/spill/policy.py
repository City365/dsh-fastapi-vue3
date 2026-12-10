"""Oversized tool-output spill storage and notice recognition.

Counterpart of ``packages/spill/spill-local/src/store.ts`` and
``packages/spill/spill-policy/src/notice.ts``:

* When a tool's text output exceeds ``max_inline_tokens`` (default ``12_500``
  tokens, ~50,000 characters), :class:`SpillStore` writes the full output to
  ``<root>/<sessionId>/<callId>.txt`` and returns a truncated preview followed
  by the canonical notice::

      [output spilled to <path>; read ranges with the read tool]

* :func:`has_spill_notice` detects both this canonical notice and the
  TypeScript ``spill-policy`` parenthesized notice format so replayed logs
  from either implementation are recognized identically.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "CHARS_PER_TOKEN",
    "DEFAULT_MAX_INLINE_CHARS",
    "DEFAULT_MAX_INLINE_TOKENS",
    "SpillRecord",
    "SpillResult",
    "SpillStore",
    "encode_segment",
    "estimate_tokens",
    "format_spill_notice",
    "has_spill_notice",
]

DEFAULT_MAX_INLINE_TOKENS = 12_500
"""Default inline token budget before tool output spills to disk."""

CHARS_PER_TOKEN = 4
"""Heuristic character-to-token ratio matching ``~50,000`` chars at 12,500 tokens."""

DEFAULT_MAX_INLINE_CHARS = DEFAULT_MAX_INLINE_TOKENS * CHARS_PER_TOKEN
"""Default inline character budget (~50,000 chars)."""

_SAFE_CHAR = re.compile(r"^[A-Za-z0-9._-]$")
_CANONICAL_NOTICE_RE = re.compile(
    r"\[output spilled to .+; read ranges with the read tool\]\s*$",
    re.DOTALL,
)
_TS_NOTICE_LOCATION = " Full formatted result stored at: "
_TS_NOTICE_GUIDANCE_SEP = ". "


@dataclass(frozen=True)
class SpillRecord:
    """Metadata for one spilled output file written to disk."""

    path: Path
    bytes: int
    chars: int
    session_id: str
    call_id: str


@dataclass(frozen=True)
class SpillResult:
    """Outcome of applying the spill policy to one tool output."""

    text: str
    spilled: bool
    path: Path | None = None
    original_chars: int = 0
    omitted_chars: int = 0


def encode_segment(raw: str) -> str:
    """Encode an arbitrary identifier as one injective, traversal-safe path segment.

    Mirrors ``encodeSegment`` in ``packages/spill/spill-local/src/store.ts``:
    neutralizes ``../``, separators, ``.``/``..``, and NUL bytes while keeping
    ordinary ASCII identifiers human-readable.

    :param raw: untrusted session or call identifier.
    :returns: one filesystem-safe path segment.
    """
    if raw == "":
        return "~"
    if raw == ".":
        return "~002E"
    if raw == "..":
        return "~002E~002E"
    parts: list[str] = []
    for ch in raw:
        if ch != "~" and _SAFE_CHAR.match(ch):
            parts.append(ch)
        else:
            parts.append(f"~{ord(ch):04X}")
    return "".join(parts)


def estimate_tokens(text: str, *, chars_per_token: int = CHARS_PER_TOKEN) -> int:
    """Estimate the token count of ``text`` using the configured character ratio.

    :param text: tool output text.
    :param chars_per_token: positive characters-per-token divisor.
    :returns: estimated integer token count.
    """
    if not text:
        return 0
    return math.ceil(len(text) / max(1, chars_per_token))


def format_spill_notice(path: Path | str) -> str:
    """Format the canonical spill notice pointing at ``path``.

    :param path: absolute or workspace-visible path of the spilled output file.
    :returns: canonical notice string.
    """
    return f"[output spilled to {path}; read ranges with the read tool]"


def _has_ts_spill_notice(text: str) -> bool:
    """Recognize the TypeScript ``packages/spill/spill-policy/src/notice.ts`` spelling."""
    trimmed = text.rstrip()
    if not trimmed.endswith(")"):
        return False
    start = 0
    while True:
        next_idx = trimmed.find("\n\n(", start)
        candidate = trimmed[start : -1 if next_idx < 0 else next_idx]
        location = candidate.find(_TS_NOTICE_LOCATION, 1)
        if candidate.startswith("(") and location >= 0:
            after_loc = start + location + len(_TS_NOTICE_LOCATION)
            if trimmed.find(_TS_NOTICE_GUIDANCE_SEP, after_loc) >= 0:
                return True
        if next_idx < 0:
            return False
        start = next_idx + 2


def has_spill_notice(text: str) -> bool:
    """Whether ``text`` ends with a canonical or TS-format spill notice.

    :param text: complete tool output string.
    :returns: ``True`` when a spill notice occupies the tail of ``text``.
    """
    if not isinstance(text, str) or not text:
        return False
    if _CANONICAL_NOTICE_RE.search(text):
        return True
    return _has_ts_spill_notice(text)


_GAP = "\n\n[...]\n\n"


def _retain_head_tail(text: str, budget_chars: int) -> str:
    """Retain contiguous head and tail slices within ``budget_chars``.

    Mirrors ``packages/spill/spill-policy/src/retention.ts`` (``retainContent``):
    splits ``budget_chars`` across head and tail separated by ``\\n\\n[...]\\n\\n``
    so trailing locators (e.g. an inner spill notice inside a large
    ``session_event_read`` result) remain visible when secondary spilling occurs.
    """
    if budget_chars <= 0:
        return ""
    if len(text) <= budget_chars:
        return text
    usable = budget_chars - len(_GAP)
    if usable <= 0:
        return _truncate_preview(text, budget_chars)
    head_budget = math.ceil(usable / 2)
    tail_budget = usable - head_budget
    head = text[:head_budget]
    tail = text[len(text) - tail_budget :] if tail_budget > 0 else ""
    if not tail:
        return head
    if not head:
        return tail
    return f"{head}{_GAP}{tail}"


def _truncate_preview(text: str, budget_chars: int) -> str:
    """Take a clean prefix preview of ``text`` within ``budget_chars``."""
    if budget_chars <= 0:
        return ""
    if len(text) <= budget_chars:
        return text
    snippet = text[:budget_chars]
    # Prefer cutting at a newline in the trailing 20% so lines stay intact.
    last_nl = snippet.rfind("\n")
    if last_nl >= int(budget_chars * 0.8):
        return snippet[:last_nl]
    return snippet


class SpillStore:
    """Local filesystem store and inline-budget policy for oversized tool outputs.

    :param root: directory owning per-session spill subdirectories. When
        ``None``, a private temporary directory is created lazily.
    :param max_inline_tokens: maximum estimated tokens kept inline before
        spilling (default ``12_500``, ~50,000 chars).
    :param chars_per_token: characters per token divisor (default ``4``).
    :param preview_chars: optional explicit preview length retained alongside
        the spill notice; defaults to ``min(max_inline_chars // 2, 4_000)``
        clamped below ``max_inline_chars``.
    """

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        max_inline_tokens: int = DEFAULT_MAX_INLINE_TOKENS,
        chars_per_token: int = CHARS_PER_TOKEN,
        preview_chars: int | None = None,
    ) -> None:
        if max_inline_tokens < 1:
            raise ValueError(f"spill: max_inline_tokens must be >= 1, got {max_inline_tokens}")
        if chars_per_token < 1:
            raise ValueError(f"spill: chars_per_token must be >= 1, got {chars_per_token}")
        self._root = Path(root).expanduser().resolve() if root is not None else None
        self._max_inline_tokens = max_inline_tokens
        self._chars_per_token = chars_per_token
        self._preview_chars = preview_chars

    @property
    def root(self) -> Path:
        """Resolved spill root directory (created lazily when omitted)."""
        if self._root is None:
            self._root = Path(tempfile.mkdtemp(prefix="dsh-spill-")).resolve()
        return self._root

    @property
    def max_inline_tokens(self) -> int:
        """Configured inline token ceiling."""
        return self._max_inline_tokens

    @property
    def max_inline_chars(self) -> int:
        """Configured inline character ceiling."""
        return self._max_inline_tokens * self._chars_per_token

    def session_dir(self, session_id: str) -> Path:
        """Return the safe per-session spill directory ``<root>/<sessionId>``."""
        return self.root / encode_segment(session_id)

    def path_for(self, session_id: str, call_id: str) -> Path:
        """Return the spill file path ``<root>/<sessionId>/<callId>.txt``."""
        safe_call = encode_segment(call_id)
        if not safe_call.endswith(".txt"):
            safe_call = f"{safe_call}.txt"
        return self.session_dir(session_id) / safe_call

    def should_spill(self, text: str, *, max_inline_tokens: int | None = None) -> bool:
        """Whether ``text`` exceeds the inline budget and should spill to disk.

        :param text: tool output text.
        :param max_inline_tokens: optional per-call override.
        :returns: ``True`` when ``text`` exceeds the inline limit and does not
            already carry a spill notice.
        """
        if not text or has_spill_notice(text):
            return False
        limit_tokens = self._max_inline_tokens if max_inline_tokens is None else max_inline_tokens
        return len(text) > limit_tokens * self._chars_per_token

    def write(self, session_id: str, call_id: str, content: str) -> SpillRecord:
        """Persist full ``content`` to ``<root>/<sessionId>/<callId>.txt``.

        :param session_id: owning session identifier.
        :param call_id: tool call identifier.
        :param content: full UTF-8 output text to store.
        :returns: :class:`SpillRecord` describing the saved file.
        """
        target = self.path_for(session_id, call_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(target.parent, 0o700)
            except OSError:
                pass
        raw_bytes = content.encode("utf-8")
        target.write_bytes(raw_bytes)
        if os.name != "nt":
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
        return SpillRecord(
            path=target,
            bytes=len(raw_bytes),
            chars=len(content),
            session_id=session_id,
            call_id=call_id,
        )

    def maybe_spill(
        self,
        session_id: str,
        call_id: str,
        text: str,
        *,
        max_inline_tokens: int | None = None,
    ) -> SpillResult:
        """Spill ``text`` when it exceeds the inline budget, else return it untouched.

        :param session_id: owning session identifier.
        :param call_id: tool call identifier.
        :param text: tool output text.
        :param max_inline_tokens: optional per-call token cap override.
        :returns: :class:`SpillResult` with inline or preview+notice text.
        """
        if not self.should_spill(text, max_inline_tokens=max_inline_tokens):
            return SpillResult(
                text=text,
                spilled=False,
                path=None,
                original_chars=len(text),
                omitted_chars=0,
            )

        record = self.write(session_id, call_id, text)
        notice = format_spill_notice(record.path)
        limit_tokens = self._max_inline_tokens if max_inline_tokens is None else max_inline_tokens
        limit_chars = limit_tokens * self._chars_per_token

        if self._preview_chars is not None:
            preview_budget = max(0, min(self._preview_chars, max(0, limit_chars - len(notice) - 2)))
        else:
            default_preview = min(limit_chars // 2, 4_000)
            preview_budget = max(0, min(default_preview, max(0, limit_chars - len(notice) - 2)))

        preview = _retain_head_tail(text, preview_budget)
        retained_chars = len(preview) - (len(_GAP) if _GAP in preview else 0)
        omitted_chars = max(0, len(text) - max(0, retained_chars))
        combined = f"{preview}\n\n{notice}" if preview else notice
        return SpillResult(
            text=combined,
            spilled=True,
            path=record.path,
            original_chars=len(text),
            omitted_chars=omitted_chars,
        )

    def cleanup_session(self, session_id: str) -> None:
        """Delete all spilled files owned by ``session_id`` if present."""
        directory = self.session_dir(session_id)
        if directory.is_dir():
            shutil.rmtree(directory, ignore_errors=True)
