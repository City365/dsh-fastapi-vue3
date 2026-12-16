"""Durable workspace guidance, projected after user input and before runtime context."""
import hashlib
import json
import os
import stat
from pathlib import Path

from dsh.contracts import TextBlock, create_user_message
from .agent_instructions import (
    DEFAULT_MAX_BYTES, INSTRUCTION_FILE_CANDIDATES, LOCAL_INSTRUCTION_FILE_CANDIDATES,
    LoadedInstructionFile, _dedup_by_group, _render_budgeted, ancestor_chain, find_project_root,
)

MAX_SOURCE = 1 << 20
NAMES = (*INSTRUCTION_FILE_CANDIDATES, *LOCAL_INSTRUCTION_FILE_CANDIDATES)


def _version(path):
    """Detect edits between steps without keeping file contents in a second cache."""
    try:
        info = path.stat()
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, RuntimeError, ValueError):
        return "unavailable"


def _read(path, display, group, root):
    try:
        path = path.resolve()
        if not path.is_relative_to(root):
            return None
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SOURCE:
            return None
        with path.open("rb") as stream:
            raw = stream.read(MAX_SOURCE + 1)
        if len(raw) <= MAX_SOURCE and raw.strip():
            return LoadedInstructionFile(str(path), display, raw.decode("utf-8-sig"), group)
    except (FileNotFoundError, NotADirectoryError):
        return None


class InstructionContext:
    def __init__(self, session, home):
        self.session = session
        self.home = home.resolve()
        self.shared = Path(os.getenv("DSH_AGENTS_HOME") or Path.home() / ".agents").resolve()
        self.cwd = Path(session.header.cwd).resolve() if session.header.cwd else None
        self.root = find_project_root(self.cwd) if self.cwd else None
        self.directories = set(ancestor_chain(self.root, self.cwd)) if self.cwd else set()
        self.identity = json.dumps(dict(
            projectRoot=os.path.relpath(self.root, self.cwd) if self.root != self.cwd else "",
            projectRootMarkers=[".git"], maxBytes=DEFAULT_MAX_BYTES, maxSourceBytes=MAX_SOURCE,
            instructionFileCandidates=INSTRUCTION_FILE_CANDIDATES,
            localInstructionFileCandidates=LOCAL_INSTRUCTION_FILE_CANDIDATES,
        ), separators=(",", ":"))
        self.dirty = True
        self.generation = None
        self.versions = None
        # Recover discovered directories even when a checkpoint replaced the baseline.
        for event in session.events:
            if event.type == "user/message" and event.data.source.kind == "agent-instructions":
                for change in event.data.source.changes:
                    path = change.get("path")
                    if (self.root and isinstance(path, str) and not path.startswith("~")
                            and not Path(path).anchor and Path(path).name in NAMES):
                        self.touch(path, self.root)

    def touch(self, path, cwd):
        self.dirty = True
        if not self.root or not isinstance(path, str) or not path:
            return
        try:
            raw = Path(path)
            if (raw.anchor and not raw.is_absolute()) or ".." in raw.parts:
                return
            candidate = Path(cwd or self.cwd) / raw
            if not candidate.is_relative_to(self.root):
                return
            parent = candidate.parent.resolve()
            if parent.is_relative_to(self.root) and len(self.directories) < 128:
                self.directories.update(ancestor_chain(self.root, parent))
        except (OSError, RuntimeError, ValueError):
            return

    def _candidates(self):
        yield self.home / "AGENTS.md", "~/.dsh/AGENTS.md", "global", self.home
        yield self.shared / "AGENTS.md", "~/.agents/AGENTS.md", "global", self.shared
        for directory in sorted(self.directories, key=lambda p: (len(p.parts), str(p))):
            for name in NAMES:
                path = directory / name
                yield path, path.relative_to(self.root).as_posix(), str(directory), self.root

    def _chains(self, paths, versions):
        seen = set()
        global_files, project_files = [], []
        unavailable = set()
        for candidate, version in zip(paths, versions):
            if version is None:
                continue
            try:
                item = _read(*candidate)
            except (OSError, UnicodeError, RuntimeError, ValueError):
                unavailable.add(candidate[1])
                continue
            if item and item.absolute_path not in seen:
                seen.add(item.absolute_path)
                group = global_files if item.directory_group == "global" else project_files
                group.append(item)
        chains = [_render_budgeted(_dedup_by_group(chain), DEFAULT_MAX_BYTES)
                  for chain in (global_files, project_files)]
        return chains, unavailable

    def messages(self):
        generation = self.session.surface.content_generation
        paths = list(self._candidates())
        versions = [_version(candidate[0]) for candidate in paths]
        if not self.dirty and generation == self.generation and versions == self.versions:
            return []
        chains, unavailable = self._chains(paths, versions)
        previous = {}
        baseline = False
        for message in self.session.derive_messages():
            if message.source.kind == "agent-instructions":
                if message.source.baseline:
                    baseline = getattr(message.source, "baselineIdentity", None) == self.identity
                for item in message.source.changes:
                    if item.get("action") in ("set", "replace") and isinstance(item.get("path"), str):
                        previous[item["path"]] = item.get("digest")
                    elif item.get("action") == "remove" and isinstance(item.get("path"), str):
                        previous.pop(item["path"], None)
        self.versions = versions
        current = {f.display_path: hashlib.sha1(f.content.encode()).hexdigest()
                   for chain in chains for f in chain.files}
        self.generation = generation
        self.dirty = bool(unavailable)
        if current == previous and (baseline or not current):
            return []
        removed = sorted(previous.keys() - current.keys() - unavailable)
        changes = []
        updated = [path for path in current if not baseline or current[path] != previous.get(path)]
        for path in [*removed, *updated]:
            directory = {"~/.dsh": "user-global", "~/.agents": "agents-global"}.get(
                Path(path).parent.as_posix(), Path(path).parent.as_posix())
            item = dict(scope=directory + chr(0) + Path(path).name, path=path, action="remove")
            if path in current:
                item.update(action="replace" if path in previous else "set", digest=current[path])
            changes.append(item)
        if not changes:
            return []
        blocks = []
        if previous:
            blocks.append(TextBlock(text="Workspace instructions updated. Supersede prior instructions for "
                                    "the listed paths only. Removed paths: " + json.dumps(removed)))
        if baseline:
            chains = [_render_budgeted([f for f in chain.files if f.display_path in updated],
                                        DEFAULT_MAX_BYTES) for chain in chains]
        blocks.extend(TextBlock(text=chain.text) for chain in chains if chain.text)
        source = dict(kind="agent-instructions", form="instructions", changes=changes)
        if not baseline:
            source.update(baseline=True, baselineIdentity=self.identity)
        return [create_user_message(blocks, source=source)]
