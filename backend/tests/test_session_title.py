"""Session title derivation checks.

The title is the only thing that makes a session list readable, so its
normalization and UTF-8 budgeting are pinned here rather than left to the
sidebar to discover.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dsh.session.title import (  # noqa: E402
    fallback_session_title,
    normalize_session_title,
    truncate_title_utf8,
)


def test_fallback_keeps_five_words_and_forty_bytes() -> None:
    """A long English prompt becomes a five-word, forty-byte title."""
    title = fallback_session_title(
        "Please reverse engineer this TypeScript project into Python and Vue three"
    )
    assert title == "Please reverse engineer this TypeScript"
    assert len(title.encode("utf-8")) <= 40


def test_fallback_truncates_cjk_by_bytes_not_characters() -> None:
    """CJK text has no spaces, so the byte budget is what bounds it."""
    title = fallback_session_title("我想要把整个项目源码一比一复刻成Python和Vue3的工程结构")
    assert title.startswith("我想要把整个项目源码")
    assert len(title.encode("utf-8")) <= 40


def test_controls_and_ansi_are_stripped() -> None:
    """Terminal escapes and control characters never reach a stored title."""
    assert normalize_session_title("\u001b[31mred\u001b[0m \u0007title") == "red title"
    assert normalize_session_title("line\nbreak\ttab") == "line break tab"


def test_truncation_never_splits_a_code_point() -> None:
    """The byte budget cuts on code-point boundaries."""
    assert truncate_title_utf8("中文测试", 4) == "中"
    assert truncate_title_utf8("abc", 3) == "abc"
    assert len(truncate_title_utf8("中文测试", 7).encode("utf-8")) <= 7


def test_empty_text_yields_no_title() -> None:
    """A blank prompt does not invent a title."""
    assert fallback_session_title("   \n\t ") == ""
    assert normalize_session_title("") == ""
