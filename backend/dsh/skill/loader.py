"""SKILL.md discovery, YAML frontmatter parsing, and ``load_skill`` tool.

1:1 port of ``packages/skill``: scans ``<cwd>/.agents/skills/*/SKILL.md`` and
``<home>/skills/*/SKILL.md`` using a pure-stdlib YAML frontmatter parser.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import re
from pathlib import Path
from collections.abc import Callable
from typing import Any, Literal, Sequence

from dsh.contracts import (
    HarnessError,
    TextBlock,
    ToolDefinition,
    ToolRunContext,
    UserMessage,
    create_user_message,
    extract_text_content,
)

__all__ = [
    "DEFAULT_CATALOG_DESCRIPTION_MAX_LENGTH",
    "LoadSkillTool",
    "SkillDocument",
    "SkillLoader",
    "SkillMetadata",
    "SkillSource",
    "SkillTool",
    "build_skill_pre_step_messages",
    "catalog_description",
    "digest_catalog_entries",
    "extract_invoked_skill_names",
    "is_model_invocable",
    "is_user_invocable",
    "parse_skill_markdown",
    "render_catalog_message",
    "render_catalog_update",
    "render_skill_content",
]

DEFAULT_CATALOG_DESCRIPTION_MAX_LENGTH = 500
_SKILL_INVOCATION_RE = re.compile(r"^/([a-z0-9][a-z0-9._-]{0,63})(?:\s|$)", re.IGNORECASE)

SkillSource = Literal["workspace", "home"]


@dataclass
class SkillMetadata:
    """Summary metadata discovered for one ``SKILL.md`` file."""

    name: str
    description: str
    path: str
    source: SkillSource

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON."""
        return {
            "name": self.name,
            "description": self.description,
            "path": self.path,
            "source": self.source,
        }


@dataclass
class SkillDocument:
    """Full parsed skill document including frontmatter and markdown body."""

    name: str
    description: str
    path: str
    source: SkillSource
    frontmatter: dict[str, Any]
    body: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON."""
        return {
            "name": self.name,
            "description": self.description,
            "path": self.path,
            "source": self.source,
            "frontmatter": dict(self.frontmatter),
            "body": self.body,
        }


def _strip_quotes(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        if value[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\n", "\n")
        return inner
    return value


def parse_skill_markdown(text: str) -> tuple[dict[str, Any], str]:
    """Parse ``---``-delimited YAML frontmatter and markdown body without PyYAML.

    Supports single-line ``key: value`` pairs, quoted strings, YAML block
    scalars (``|``, ``>``, ``|-``, ``>-``), and indented multiline values.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.startswith("\ufeff"):
        normalized = normalized[1:]

    if not normalized.startswith("---\n") and normalized != "---":
        return {}, normalized.strip()

    lines = normalized.split("\n")
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            end_idx = idx
            break
    if end_idx is None:
        return {}, normalized.strip()

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")

    frontmatter: dict[str, Any] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if ":" not in line or line[0].isspace():
            i += 1
            continue

        key, rest = line.split(":", 1)
        key = key.strip()
        val = rest.strip()

        if val in ("|", ">", "|-", ">-", "|+", ">+"):
            fold = val.startswith(">")
            block_lines: list[str] = []
            i += 1
            base_indent: int | None = None
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if not nxt.strip():
                    block_lines.append("")
                    i += 1
                    continue
                indent = len(nxt) - len(nxt.lstrip(" "))
                if indent == 0:
                    break
                if base_indent is None:
                    base_indent = indent
                block_lines.append(nxt[min(indent, base_indent) :])
                i += 1
            if fold:
                frontmatter[key] = " ".join(part.strip() for part in block_lines if part.strip()).strip()
            else:
                frontmatter[key] = "\n".join(block_lines).strip()
            continue

        if not val:
            # Check for indented list or continuation lines.
            collected: list[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if not nxt.strip():
                    i += 1
                    continue
                if not nxt[0].isspace():
                    break
                collected.append(nxt.strip())
                i += 1
            if collected and all(item.startswith("- ") for item in collected):
                frontmatter[key] = [_strip_quotes(item[2:]) for item in collected]
            else:
                frontmatter[key] = " ".join(collected).strip()
            continue

        # Single-line value possibly followed by indented continuation lines.
        parts = [_strip_quotes(val)]
        i += 1
        while i < len(fm_lines):
            nxt = fm_lines[i]
            if not nxt.strip():
                break
            if nxt[0].isspace() and not nxt.lstrip().startswith("- "):
                parts.append(nxt.strip())
                i += 1
            else:
                break
        frontmatter[key] = " ".join(parts).strip()

    return frontmatter, body


class SkillLoader:
    """Discovers and loads ``SKILL.md`` files from workspace and home roots."""

    def __init__(self, home: Path | None = None) -> None:
        self._home = Path(home) if home is not None else None

    def _scan_dir(
        self, root: Path, source: SkillSource, *, standard: bool = False,
        allowed: Callable[[Path], bool] | None = None,
    ) -> list[SkillDocument]:
        if (allowed is not None and not allowed(root)) or not root.is_dir():
            return []
        docs: list[SkillDocument] = []
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_dir():
                if standard and entry.name == ".system":
                    continue
                skill_file = entry / "SKILL.md"
            elif standard and entry.suffix == ".md":
                skill_file = entry
            else:
                continue
            if (allowed is not None and not allowed(skill_file)) or not skill_file.is_file():
                continue
            try:
                raw = skill_file.read_text(encoding="utf-8")
            except OSError:
                continue
            frontmatter, body = parse_skill_markdown(raw)
            name = str(frontmatter.get("name") or entry.name).strip()
            description = str(frontmatter.get("description") or "").strip()
            if standard and (
                not frontmatter.get("name") or not description
                or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None
            ):
                continue
            docs.append(
                SkillDocument(
                    name=name,
                    description=description,
                    path=str(skill_file.resolve()),
                    source=source,
                    frontmatter=frontmatter,
                    body=body,
                )
            )
        return docs

    def _discover_documents(
        self, cwd: str | Path | None = None, *, allowed: Callable[[Path], bool] | None = None,
    ) -> dict[str, SkillDocument]:
        discovered: dict[str, SkillDocument] = {}
        # Load home skills first so workspace skills take precedence on name collisions.
        if self._home is not None and allowed is None:
            for doc in self._scan_dir(self._home / "skills", "home"):
                discovered[doc.name] = doc
        if cwd is not None:
            workspace_skills = Path(cwd) / ".agents" / "skills"
            for doc in self._scan_dir(workspace_skills, "workspace", allowed=allowed):
                discovered[doc.name] = doc
        return discovered

    def list_skills(self, cwd: str | Path | None = None) -> list[SkillMetadata]:
        """List discovered skills across workspace ``.agents/skills`` and ``<home>/skills``."""
        docs = self._discover_documents(cwd)
        result = [
            SkillMetadata(
                name=doc.name,
                description=doc.description,
                path=doc.path,
                source=doc.source,
            )
            for doc in docs.values()
        ]
        result.sort(key=lambda item: item.name.lower())
        return result

    def load_skill(
        self, name: str, cwd: str | Path | None = None, *, allowed: Callable[[Path], bool] | None = None,
    ) -> SkillDocument:
        """Load one skill's frontmatter and full markdown body by ``name``."""
        if not name or not name.strip():
            raise HarnessError("skill name must be non-empty", "INVALID_REQUEST")
        docs = self._discover_documents(cwd, allowed=allowed)
        target = name.strip()
        if target in docs:
            return docs[target]
        for key, doc in docs.items():
            if key.lower() == target.lower():
                return doc
        raise HarnessError(f'skill "{target}" not found', "SKILL_NOT_FOUND")


class StandardSkillLoader(SkillLoader):
    """Discover the preset's project, plugin and user skills in precedence order."""

    def __init__(self, home: Path) -> None:
        super().__init__(home)
        shared_home = os.environ.get("DSH_AGENTS_HOME")
        self._shared_skills = (Path(shared_home) if shared_home else Path.home() / ".agents") / "skills"
        raw = os.environ.get("DSH_FASTAPI_STANDARD_SKILL_DIRS", "")
        self._plugin_skills = [Path(path).expanduser().resolve() for path in raw.split(os.pathsep) if path]

    def _discover_documents(
        self, cwd: str | Path | None = None, *, allowed: Callable[[Path], bool] | None = None,
    ) -> dict[str, SkillDocument]:
        if allowed is not None:
            return super()._discover_documents(cwd, allowed=allowed)
        roots: list[tuple[Path, SkillSource]] = []
        if cwd is not None:
            directory = Path(cwd).resolve()
            project = next(
                (parent for parent in (directory, *directory.parents) if (parent / ".git").exists()),
                directory,
            )
            roots.extend((project / name / "skills", "workspace") for name in (".dsh", ".agents"))
        roots.extend((path, "home") for path in self._plugin_skills)
        if self._home is not None:
            roots.append((self._home / "skills", "home"))
        roots.append((self._shared_skills, "home"))
        discovered: dict[str, SkillDocument] = {}
        for root, source in roots:
            for doc in self._scan_dir(root, source, standard=True):
                discovered.setdefault(doc.name, doc)
        return discovered


class SkillTool(ToolDefinition):
    """Model-facing ``skill`` tool matching DeepSeek Harness 0.2.2-rc.5 ``tool-skill``."""

    name = "skill"
    plugin_lookup = None
    description = (
        "Load the full instructions for a skill. Call it before acting on a task that "
        "names or clearly matches a skill in the session skill catalog."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "The exact skill name from the available skills list.",
            },
        },
        "required": ["name"],
    }

    def __init__(self, loader: SkillLoader) -> None:
        self._loader = loader

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        name = str(payload.get("name") or "")
        if self.plugin_lookup and exec_ctx.session:
            plugin_skill = await self.plugin_lookup(name, exec_ctx.session)
            if plugin_skill is not None:
                return plugin_skill
        cwd = exec_ctx.cwd or None
        access = getattr(exec_ctx.sandbox_policy, "directory_access", None)
        doc = self._loader.load_skill(name, cwd=cwd, allowed=access.allows if access else None)
        if not is_model_invocable(doc):
            raise HarnessError(
                f'skill "{doc.name}" is not available for model invocation',
                "SKILL_NOT_INVOCABLE",
            )
        return {
            "name": doc.name,
            "provider": doc.source,
            "content": doc.body,
            "rendered": render_skill_content(doc),
            "skill": doc.to_dict(),
        }

    def is_concurrency_safe(self, args: Any) -> bool:
        return True


class LoadSkillTool(ToolDefinition):
    """Load the full instructions for a named ``SKILL.md`` skill."""

    name = "load_skill"
    description = "Load a skill's SKILL.md instructions by name from workspace or home skill directories."
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Skill name to load."},
        },
        "required": ["name"],
    }

    def __init__(self, loader: SkillLoader) -> None:
        self._loader = loader

    async def execute(self, args: Any, exec_ctx: ToolRunContext) -> dict[str, Any]:
        payload = args if isinstance(args, dict) else {}
        name = str(payload.get("name") or "")
        cwd = exec_ctx.cwd or None
        access = getattr(exec_ctx.sandbox_policy, "directory_access", None)
        doc = self._loader.load_skill(name, cwd=cwd, allowed=access.allows if access else None)
        return {"skill": doc.to_dict()}

    def is_concurrency_safe(self, args: Any) -> bool:
        return True


def _bool_flag(frontmatter: dict[str, Any], key: str, default: bool) -> bool:
    raw = frontmatter.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("true", "yes", "1"):
        return True
    if text in ("false", "no", "0"):
        return False
    return default


def is_model_invocable(doc: SkillDocument) -> bool:
    """Return whether the model may discover and call ``doc`` via the skill tool."""
    return not _bool_flag(doc.frontmatter, "disable-model-invocation", False)


def is_user_invocable(doc: SkillDocument) -> bool:
    """Return whether a human user may invoke ``doc`` directly with ``/<name>``."""
    return _bool_flag(doc.frontmatter, "user-invocable", True)


def _escape_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def catalog_description(text: str, max_length: int = DEFAULT_CATALOG_DESCRIPTION_MAX_LENGTH) -> str:
    """Normalize whitespace and clamp a skill description to ``max_length`` characters."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_length:
        return collapsed
    return collapsed[: max(0, max_length - 3)].rstrip() + "..."


def digest_catalog_entries(
    entries: Sequence[dict[str, str]],
    incomplete: bool = False,
) -> str:
    """Stable SHA-256 digest matching 0.2.2-rc.5 ``digestCatalogEntries``."""
    canonical = "\n".join(
        json.dumps([e.get("name", ""), e.get("description", "")], ensure_ascii=False)
        for e in entries
    )
    h = hashlib.sha256()
    if incomplete:
        h.update(b"incomplete\n")
    h.update(canonical.encode("utf-8"))
    return h.hexdigest()


def _render_catalog_entries(entries: Sequence[dict[str, str]]) -> list[str]:
    return [f"- `{entry['name']}`: {_escape_text(entry.get('description', ''))}" for entry in entries]


def _incomplete_catalog_notice() -> str:
    return (
        "Some skills could not be checked. Only confirmed skills are listed; a lower-priority "
        "definition of the same name may be selected when a preferred source is unavailable. "
        "Discovery will be retried on the next request."
    )


def render_catalog_message(
    entries: Sequence[dict[str, str]],
    incomplete: bool = False,
) -> UserMessage:
    """Render the initial ``skill-catalog`` session message matching 0.2.2-rc.5."""
    entry_list = [{"name": e["name"], "description": e.get("description", "")} for e in entries]
    lines = [
        "<system-reminder>",
        (
            "No skills could be confirmed in this discovery attempt."
            if not entry_list
            else "A skill is a reusable set of task-specific instructions. The following skills are available in this session:"
        ),
        "",
        "<available_skills>",
        *_render_catalog_entries(entry_list),
        "</available_skills>",
        "",
    ]
    if incomplete:
        lines.extend([_incomplete_catalog_notice(), ""])
    lines.append(
        "Wait for an updated catalog before calling the `skill` tool. Do not infer skill instructions from an empty catalog."
        if not entry_list
        else "If the user names a skill, or the task clearly matches a skill's description, call the `skill` tool with the exact skill name before taking task actions. Load all applicable skills, then follow their full instructions. This catalog contains summaries only; do not infer or follow a skill's instructions until it has been loaded."
    )
    lines.append(
        "A user may also invoke a skill directly; its <skill_content> block then appears in this conversation. Follow it, and do not call the `skill` tool again for that skill."
    )
    lines.append("</system-reminder>")
    source: dict[str, Any] = {
        "kind": "skill-catalog",
        "form": "catalog",
        "entries": entry_list,
    }
    if incomplete:
        source["incomplete"] = True
    return create_user_message([TextBlock(text="\n".join(lines))], source=source)


def render_catalog_update(
    entries: Sequence[dict[str, str]],
    incomplete: bool = False,
) -> UserMessage:
    """Render a replacement ``skill-catalog`` message when available skills changed."""
    entry_list = [{"name": e["name"], "description": e.get("description", "")} for e in entries]
    if not entry_list:
        availability = [
            (
                "No skills could be confirmed in this discovery attempt. Do not use names from earlier skill catalogs."
                if incomplete
                else "No skills are currently available through the `skill` tool. Do not use names from earlier skill catalogs."
            ),
            "A user may still invoke a skill directly; its <skill_content> block then appears in this conversation. Follow it, and do not call the `skill` tool for it.",
        ]
    else:
        availability = [
            "Use only names in this replacement catalog. If the user names a listed skill, or the task clearly matches its description, call the `skill` tool with the exact name before acting.",
            "A user may also invoke a skill directly; its <skill_content> block then appears in this conversation. Follow it, and do not call the `skill` tool again for that skill.",
        ]
    lines = [
        "<system-reminder>",
        (
            "Skill discovery is incomplete. This catalog of currently available skills replaces every earlier available-skills list in this session:"
            if incomplete
            else "The available skill catalog changed. This complete catalog replaces every earlier available-skills list in this session:"
        ),
        "",
        "<available_skills>",
        *_render_catalog_entries(entry_list),
        "</available_skills>",
        "",
    ]
    if incomplete:
        lines.extend([_incomplete_catalog_notice(), ""])
    lines.extend(availability)
    lines.append("</system-reminder>")
    source: dict[str, Any] = {
        "kind": "skill-catalog",
        "form": "catalog",
        "update": True,
        "entries": entry_list,
    }
    if incomplete:
        source["incomplete"] = True
    return create_user_message([TextBlock(text="\n".join(lines))], source=source)


def render_skill_content(doc: SkillDocument) -> str:
    """Render one skill's instructions inside ``<skill_content>`` tags."""
    skill_dir = str(Path(doc.path).parent)
    return "\n".join(
        [
            f'<skill_content name="{doc.name}" base="{_escape_text(skill_dir)}">',
            doc.body.strip(),
            "</skill_content>",
        ]
    )


def extract_invoked_skill_names(messages: Sequence[Any]) -> list[str]:
    """Extract unique ``/<skill>`` names from human-authored claimed messages."""
    found: list[str] = []
    seen: set[str] = set()
    for msg in messages:
        source = getattr(msg, "source", None)
        if getattr(source, "kind", None) != "user":
            continue
        content = getattr(msg, "content", None) or []
        text = extract_text_content(list(content)).lstrip()
        if not text:
            continue
        first_line = text.splitlines()[0].strip()
        match = _SKILL_INVOCATION_RE.match(first_line)
        if not match:
            continue
        candidate = match.group(1)
        lowered = candidate.lower()
        if lowered not in seen:
            seen.add(lowered)
            found.append(candidate)
    return found


def _catalog_history(session: Any) -> tuple[bool, str | None]:
    """Inspect session surface messages and log events for prior ``skill-catalog`` publications.

    :returns: ``(ever_published, visible_digest)`` matching 0.2.2-rc.5 ``catalogHistory``.
    """
    ever_published = False
    for ev in getattr(session, "events", ()) or ():
        if getattr(ev, "type", None) != "user/message":
            continue
        data = getattr(ev, "data", None)
        source = getattr(data, "source", None)
        if getattr(source, "kind", None) == "skill-catalog":
            ever_published = True

    visible_digest: str | None = None
    derive = getattr(session, "derive_messages", None)
    if callable(derive):
        for msg in derive():
            source = getattr(msg, "source", None)
            if getattr(source, "kind", None) != "skill-catalog":
                continue
            raw_entries = getattr(source, "entries", None)
            if isinstance(raw_entries, list):
                incomplete = bool(getattr(source, "incomplete", False))
                visible_digest = digest_catalog_entries(raw_entries, incomplete)
    return ever_published, visible_digest


def build_skill_pre_step_messages(
    loader: SkillLoader,
    session: Any,
    claimed_messages: Sequence[Any],
    *,
    tool_visible: bool = True,
    description_max_length: int = DEFAULT_CATALOG_DESCRIPTION_MAX_LENGTH,
    allowed: Callable[[Path], bool] | None = None,
) -> list[UserMessage]:
    """Produce durable ``skill-catalog`` and ``skill-invocation`` injections before a step.

    Order matches 0.2.2-rc.5: background ``skill-catalog`` first, then user-explicit
    ``/<name>`` ``skill-invocation`` instructions closest to the model's answer.
    """
    cwd = getattr(getattr(session, "header", None), "cwd", None) or None
    discovered = loader._discover_documents(cwd, allowed=allowed)

    injections: list[UserMessage] = []

    # 1. Skill catalog publication / update (only when skill tool is visible)
    model_docs = (
        sorted(
            (doc for doc in discovered.values() if is_model_invocable(doc)),
            key=lambda d: d.name.lower(),
        )
        if tool_visible
        else []
    )
    entries = [
        {
            "name": doc.name,
            "description": catalog_description(doc.description, description_max_length),
        }
        for doc in model_docs
    ]
    digest = digest_catalog_entries(entries, incomplete=False)
    ever_published, visible_digest = _catalog_history(session)
    if visible_digest != digest:
        if ever_published:
            injections.append(render_catalog_update(entries, incomplete=False))
        elif entries:
            injections.append(render_catalog_message(entries, incomplete=False))

    # 2. User-explicit `/<skill-name>` invocation injection (even for disable-model-invocation skills)
    for invoked_name in extract_invoked_skill_names(claimed_messages):
        doc: SkillDocument | None = discovered.get(invoked_name)
        if doc is None:
            lowered = invoked_name.lower()
            for key, cand in discovered.items():
                if key.lower() == lowered:
                    doc = cand
                    break
        if doc is None or not is_user_invocable(doc):
            continue
        injections.append(
            create_user_message(
                [TextBlock(text=render_skill_content(doc))],
                source={
                    "kind": "skill-invocation",
                    "form": "instructions",
                    "name": doc.name,
                },
            )
        )

    return injections
