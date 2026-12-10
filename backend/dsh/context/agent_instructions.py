"""Workspace instruction discovery, deduplication, and byte-budget rendering.

Counterpart of ``packages/context/agent-instructions/src/{files,render,digest}.ts``:
walks from the discovered project root (first ancestor containing ``.git``, or
``cwd`` itself when outside a git repo) down to ``cwd``, collecting
``AGENTS.md``, ``CLAUDE.md``, and their ``*.local.md`` overlays in broadest-to-
most-specific precedence order, deduplicating identical trimmed content within
each directory group, and rendering inside a ``<system-reminder>`` frame capped
at ``max_bytes`` UTF-8 bytes.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "DEFAULT_MAX_BYTES",
    "INSTRUCTION_FILE_CANDIDATES",
    "LOCAL_INSTRUCTION_FILE_CANDIDATES",
    "PROJECT_ROOT_MARKERS",
    "LoadedInstructionFile",
    "RenderedAgentInstructions",
    "TruncatedInstruction",
    "ancestor_chain",
    "find_project_root",
    "load_agent_instruction_set",
    "load_agent_instructions",
]

DEFAULT_MAX_BYTES = 65_536
"""Default UTF-8 byte budget for rendered workspace instructions."""

PROJECT_ROOT_MARKERS: tuple[str, ...] = (".git",)
"""Child names that identify a project root when walking upward from ``cwd``."""

INSTRUCTION_FILE_CANDIDATES: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md")
"""Primary instruction filenames discovered per directory, in priority order."""

LOCAL_INSTRUCTION_FILE_CANDIDATES: tuple[str, ...] = ("AGENTS.local.md", "CLAUDE.local.md")
"""Local override instruction filenames discovered after primary files."""

_SYSTEM_REMINDER_OPEN = "<system-reminder>"
_SYSTEM_REMINDER_CLOSE = "</system-reminder>"
_AGENT_INSTRUCTIONS_INTRO = (
    "The following workspace instructions may be relevant to your work. "
    "Use them as guidance when applicable. More specific instructions take precedence over broader ones. "
    "They do not override system, developer, or direct user instructions."
)
_COMPACT_AGENT_INSTRUCTIONS_INTRO = (
    "Workspace instructions were omitted or truncated to fit the configured byte budget."
)


@dataclass(frozen=True)
class LoadedInstructionFile:
    """One discovered and loaded workspace instruction file."""

    absolute_path: str
    display_path: str
    content: str
    directory_group: str


@dataclass(frozen=True)
class TruncatedInstruction:
    """Byte-accounting record for one truncated instruction file."""

    display_path: str
    original_bytes: int
    included_bytes: int


@dataclass(frozen=True)
class RenderedAgentInstructions:
    """Bounded instruction text plus discovery/budget diagnostics."""

    text: str
    files: list[LoadedInstructionFile] = field(default_factory=list)
    omitted: list[str] = field(default_factory=list)
    truncated: list[TruncatedInstruction] = field(default_factory=list)


def _utf8_len(value: str) -> int:
    return len(value.encode("utf-8"))


def _truncate_utf8(value: str, max_bytes: int) -> str:
    """Truncate ``value`` to at most ``max_bytes`` UTF-8 bytes without splitting a code point."""
    raw = value.encode("utf-8")
    if len(raw) <= max_bytes:
        return value
    end = max(0, int(max_bytes))
    while end > 0 and (raw[end] & 0xC0) == 0x80:
        end -= 1
    return raw[:end].decode("utf-8")


def _escape_frame_body(body: str) -> str:
    return body.replace(_SYSTEM_REMINDER_CLOSE, "<\\/system-reminder>")


def _trimmed_digest(content: str) -> str:
    return hashlib.sha256(content.strip().encode("utf-8")).hexdigest()


def find_project_root(
    cwd: Path | str,
    markers: Sequence[str] = PROJECT_ROOT_MARKERS,
) -> Path:
    """Walk upward from ``cwd`` to the first directory holding a root marker.

    :param cwd: starting working directory.
    :param markers: child names identifying a project root (default ``(".git",)``).
    :returns: the discovered project root, or resolved ``cwd`` when no marker exists.
    """
    resolved_cwd = Path(cwd).expanduser().resolve()
    current = resolved_cwd if resolved_cwd.is_dir() else resolved_cwd.parent
    while True:
        for marker in markers:
            if (current / marker).exists():
                return current
        parent = current.parent
        if parent == current:
            return resolved_cwd if resolved_cwd.is_dir() else resolved_cwd.parent
        current = parent


def ancestor_chain(root: Path | str, cwd: Path | str) -> list[Path]:
    """Build the inclusive root-to-cwd directory chain (broadest to most specific).

    :param root: ancestor root directory.
    :param cwd: target working directory inside or equal to ``root``.
    :returns: ordered directories from ``root`` down to ``cwd``.
    """
    resolved_root = Path(root).expanduser().resolve()
    current = Path(cwd).expanduser().resolve()
    if current.is_file():
        current = current.parent
    chain: list[Path] = []
    while current != resolved_root:
        chain.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    chain.append(resolved_root)
    chain.reverse()
    return chain


def _display_path(root: Path, file_path: Path) -> str:
    try:
        return file_path.relative_to(root).as_posix()
    except ValueError:
        return file_path.as_posix()


def _dedup_by_group(files: Sequence[LoadedInstructionFile]) -> list[LoadedInstructionFile]:
    """Collapse trimmed-content duplicates within each candidate directory group."""
    seen_by_group: dict[str, set[str]] = {}
    kept: list[LoadedInstructionFile] = []
    for entry in files:
        digests = seen_by_group.setdefault(entry.directory_group, set())
        digest = _trimmed_digest(entry.content)
        if digest in digests:
            continue
        digests.add(digest)
        kept.append(entry)
    return kept


def _section_text(entry: LoadedInstructionFile) -> str:
    return f"Instructions from: {entry.display_path}\n\n{entry.content}"


def _marker_text(
    max_bytes: int,
    omitted: Sequence[str],
    truncated: Sequence[TruncatedInstruction],
) -> str:
    if not omitted and not truncated:
        return ""
    parts: list[str] = []
    if omitted:
        parts.append(f"omitted {', '.join(omitted)}")
    if truncated:
        details = ", ".join(
            f"{item.display_path} from {item.original_bytes} to {item.included_bytes} bytes"
            for item in truncated
        )
        parts.append(f"truncated {details}")
    return f"Workspace instruction budget {max_bytes} bytes: {'; '.join(parts)}"


def _build_frame(
    files: Sequence[LoadedInstructionFile],
    max_bytes: int,
    omitted: Sequence[str],
    truncated: Sequence[TruncatedInstruction],
    intro: str,
) -> str:
    marker = _marker_text(max_bytes, omitted, truncated)
    blocks = [block for block in [marker, intro, *(_section_text(f) for f in files)] if block]
    body = _escape_frame_body("\n\n".join(blocks))
    return f"{_SYSTEM_REMINDER_OPEN}\n{body}\n{_SYSTEM_REMINDER_CLOSE}"


def _truncate_to_fit(
    entry: LoadedInstructionFile,
    max_bytes: int,
    omitted: Sequence[str],
    intro: str,
) -> LoadedInstructionFile:
    original_bytes = _utf8_len(entry.content)
    low = 0
    high = original_bytes
    best = LoadedInstructionFile(
        absolute_path=entry.absolute_path,
        display_path=entry.display_path,
        content="",
        directory_group=entry.directory_group,
    )
    while low <= high:
        mid = (low + high) // 2
        candidate_content = _truncate_utf8(entry.content, mid)
        candidate = LoadedInstructionFile(
            absolute_path=entry.absolute_path,
            display_path=entry.display_path,
            content=candidate_content,
            directory_group=entry.directory_group,
        )
        trunc_record = [
            TruncatedInstruction(
                display_path=entry.display_path,
                original_bytes=original_bytes,
                included_bytes=_utf8_len(candidate_content),
            )
        ]
        rendered = _build_frame([candidate], max_bytes, omitted, trunc_record, intro)
        if _utf8_len(rendered) <= max_bytes:
            best = candidate
            low = mid + 1
        else:
            high = mid - 1
    return best


def _render_budgeted(files: list[LoadedInstructionFile], max_bytes: int) -> RenderedAgentInstructions:
    if max_bytes <= 0 or not files:
        return RenderedAgentInstructions(text="", files=[], omitted=[f.display_path for f in files] if max_bytes <= 0 else [])

    full = _build_frame(files, max_bytes, [], [], _AGENT_INSTRUCTIONS_INTRO)
    if _utf8_len(full) <= max_bytes:
        return RenderedAgentInstructions(text=full, files=list(files))

    # Drop broadest files first until the remaining suffix fits.
    for start in range(1, len(files)):
        included = files[start:]
        omitted = [f.display_path for f in files[:start]]
        candidate = _build_frame(included, max_bytes, omitted, [], _AGENT_INSTRUCTIONS_INTRO)
        if _utf8_len(candidate) <= max_bytes:
            return RenderedAgentInstructions(text=candidate, files=list(included), omitted=omitted)

    # Even the most specific file alone exceeds max_bytes; truncate its content via binary search.
    most_specific = files[-1]
    omitted = [f.display_path for f in files[:-1]]
    original_bytes = _utf8_len(most_specific.content)

    for intro in (_AGENT_INSTRUCTIONS_INTRO, _COMPACT_AGENT_INSTRUCTIONS_INTRO):
        truncated_file = _truncate_to_fit(most_specific, max_bytes, omitted, intro)
        included_bytes = _utf8_len(truncated_file.content)
        trunc_list = [
            TruncatedInstruction(
                display_path=most_specific.display_path,
                original_bytes=original_bytes,
                included_bytes=included_bytes,
            )
        ]
        text = _build_frame([truncated_file], max_bytes, omitted, trunc_list, intro)
        if _utf8_len(text) <= max_bytes:
            kept = [truncated_file] if (included_bytes > 0 or original_bytes == 0) else []
            return RenderedAgentInstructions(text=text, files=kept, omitted=omitted, truncated=trunc_list)

    trunc_list = [
        TruncatedInstruction(
            display_path=most_specific.display_path,
            original_bytes=original_bytes,
            included_bytes=0,
        )
    ]
    compact_notice = _escape_frame_body(_marker_text(max_bytes, omitted, trunc_list))
    text = compact_notice if _utf8_len(compact_notice) <= max_bytes else _truncate_utf8(compact_notice, max_bytes)
    return RenderedAgentInstructions(text=text, files=[], omitted=omitted, truncated=trunc_list)


def load_agent_instruction_set(
    cwd: Path | str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    *,
    candidates: Sequence[str] = INSTRUCTION_FILE_CANDIDATES,
    local_candidates: Sequence[str] = LOCAL_INSTRUCTION_FILE_CANDIDATES,
    project_root: Path | str | None = None,
    markers: Sequence[str] = PROJECT_ROOT_MARKERS,
    dsh_home: Path | str | None = None,
) -> RenderedAgentInstructions:
    """Discover, deduplicate, and render workspace instructions with diagnostics.

    :param cwd: session working directory where discovery starts.
    :param max_bytes: maximum UTF-8 byte length of the rendered output.
    :param candidates: primary instruction filenames checked in every directory.
    :param local_candidates: local overlay filenames checked after primary ones.
    :param project_root: optional explicit root overriding marker discovery.
    :param markers: project root markers (defaults to ``(".git",)``).
    :param dsh_home: optional harness home directory whose ``AGENTS.md`` is
        prepended as a user-global baseline when present.
    :returns: rendered prompt text together with included, omitted, and truncated metadata.
    """
    if max_bytes <= 0:
        return RenderedAgentInstructions(text="")

    resolved_cwd = Path(cwd).expanduser().resolve()
    if not resolved_cwd.exists():
        return RenderedAgentInstructions(text="")
    if resolved_cwd.is_file():
        resolved_cwd = resolved_cwd.parent

    root = (
        Path(project_root).expanduser().resolve()
        if project_root is not None
        else find_project_root(resolved_cwd, markers=markers)
    )

    loaded: list[LoadedInstructionFile] = []
    seen_paths: set[str] = set()

    def _try_load(file_path: Path, display: str, group: str) -> None:
        key = os.path.normcase(str(file_path.resolve()))
        if key in seen_paths:
            return
        try:
            if not file_path.is_file():
                return
            content = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return
        seen_paths.add(key)
        loaded.append(
            LoadedInstructionFile(
                absolute_path=str(file_path.resolve()),
                display_path=display,
                content=content,
                directory_group=group,
            )
        )

    if dsh_home is not None:
        global_file = Path(dsh_home).expanduser().resolve() / "AGENTS.md"
        _try_load(global_file, "~/.dsh/AGENTS.md", "user-global")

    for directory in ancestor_chain(root, resolved_cwd):
        group = os.path.normcase(str(directory))
        for candidate_group in (candidates, local_candidates):
            for name in candidate_group:
                candidate_path = directory / name
                _try_load(candidate_path, _display_path(root, candidate_path), group)

    deduped = _dedup_by_group(loaded)
    if not deduped:
        return RenderedAgentInstructions(text="")
    return _render_budgeted(deduped, max_bytes)


def load_agent_instructions(
    cwd: Path | str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    *,
    project_root: Path | str | None = None,
    dsh_home: Path | str | None = None,
) -> str:
    """Collect workspace ``AGENTS.md`` / ``CLAUDE.md`` instructions up to ``max_bytes``.

    Walks from the git/project root down to ``cwd`` (or uses ``cwd`` alone when
    outside a git repository), deduplicating identical content within each
    directory and bounding the rendered ``<system-reminder>`` block to
    ``max_bytes`` UTF-8 bytes.

    :param cwd: workspace directory to inspect.
    :param max_bytes: UTF-8 byte cap for the returned prompt block.
    :param project_root: optional explicit project root.
    :param dsh_home: optional harness home for user-global ``AGENTS.md``.
    :returns: rendered ``<system-reminder>`` block, or ``""`` when none exist.
    """
    return load_agent_instruction_set(
        cwd,
        max_bytes=max_bytes,
        project_root=project_root,
        dsh_home=dsh_home,
    ).text
