"""Disk-backed employee blueprints and per-workspace group bindings."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from dsh.contracts import HarnessError

DispatchMode = Literal["per_group", "per_task"]
WorkspaceScope = Literal["isolated", "read_project", "write_project"]
EmployeePreset = Literal["read-only", "workspace-write"]
GROUP_DIRECTORY = ".dsh-group"
SOURCE_ROOT = Path(__file__).resolve().parents[3]
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_RESERVED_IDS = {"con", "prn", "aux", "nul", *(f"{prefix}{i}" for prefix in ("com", "lpt") for i in range(10))}


def employee_id(value: str) -> str:
    """Validate a portable, single-segment employee ID."""
    if not _ID.fullmatch(value) or value in _RESERVED_IDS:
        raise HarnessError("员工 ID 只能使用小写字母、数字和连字符", "INVALID_EMPLOYEE")
    return value


class EmployeeModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider: str | None = Field(None, min_length=1, max_length=140)
    model: str | None = Field(None, min_length=1, max_length=200)
    reasoningEffort: str | None = Field(None, min_length=1, max_length=80)


class EmployeeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str
    name: str = Field(min_length=1, max_length=80)
    summary: str = Field(min_length=1, max_length=500)
    enabled: bool = Field(default=True, strict=True)
    avatarColor: str = Field(default="#0284c7", pattern=r"^#[0-9A-Fa-f]{6}$")
    dispatchMode: DispatchMode = "per_group"
    workspaceScope: WorkspaceScope = "isolated"
    model: EmployeeModel = Field(default_factory=EmployeeModel)
    permissionPreset: EmployeePreset = "workspace-write"
    skills: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        return employee_id(value)

    @field_validator("skills")
    @classmethod
    def validate_skills(cls, names: list[str]) -> list[str]:
        return list(dict.fromkeys(employee_id(name) for name in names))


class EmployeeBlueprint(BaseModel):
    config: EmployeeConfig
    prompt: str

    def to_wire(self) -> dict:
        return {**self.config.model_dump(), "prompt": self.prompt}


def _atomic_text(path: Path, text: str) -> None:
    fd, name = tempfile.mkstemp(prefix=".employee-", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _physical_child(parent: Path, name: str) -> Path:
    child = parent / name
    if child.is_symlink() or child.resolve() != child:
        raise HarnessError(f"员工文件路径经过重定向：{child}", "EMPLOYEE_PATH_UNSAFE")
    return child


class EmployeeCatalog:
    """Read blueprints on demand so edits and enable switches take effect immediately."""

    def __init__(self, root: Path | None = None) -> None:
        configured = os.environ.get("DSH_PERSONALITY_EMPLOYEES_DIR")
        self.root = (root or (Path(configured) if configured else SOURCE_ROOT / "backend" / "personality-employee")).resolve()
        self._lock = RLock()

    def _directory(self, key: str) -> Path:
        return _physical_child(self.root, employee_id(key))

    def get(self, key: str) -> EmployeeBlueprint:
        with self._lock:
            directory = self._directory(key)
            config_path = _physical_child(directory, "employee.json")
            if not config_path.is_file():
                raise HarnessError(f"找不到个性员工「{key}」", "EMPLOYEE_NOT_FOUND")
            try:
                config = EmployeeConfig.model_validate_json(config_path.read_text(encoding="utf-8"))
                prompt = _physical_child(directory, "PROMPT.md").read_text(encoding="utf-8")
                if config.id != key:
                    raise ValueError("员工 ID 与目录名不一致")
            except (OSError, ValueError, HarnessError) as error:
                raise HarnessError(f"无法读取个性员工「{key}」的配置：{error}", "INVALID_EMPLOYEE") from error
            return EmployeeBlueprint(config=config, prompt=prompt)

    def list(self, *, enabled_only: bool = False) -> list[EmployeeBlueprint]:
        with self._lock:
            if not self.root.is_dir():
                return []
            employees = [
                self.get(entry.name)
                for entry in self.root.iterdir()
                if _ID.fullmatch(entry.name) and (entry / "employee.json").is_file()
            ]
            return sorted(
                (item for item in employees if not enabled_only or item.config.enabled),
                key=lambda item: (not item.config.enabled, item.config.name.casefold(), item.config.id),
            )

    def find(self, selector: str) -> EmployeeBlueprint | None:
        employees = self.list()
        return next((item for item in employees if item.config.id == selector), None) or next(
            (item for item in employees if item.config.name.casefold() == selector.casefold()), None
        )

    def require_enabled(self, selector: str) -> EmployeeBlueprint:
        employee = self.find(selector)
        if employee is None:
            raise HarnessError(f"找不到个性员工「{selector}」", "EMPLOYEE_NOT_FOUND")
        if not employee.config.enabled:
            raise HarnessError(f"个性员工「{employee.config.name}」当前未启用", "EMPLOYEE_DISABLED")
        return employee

    def save(self, values: dict, *, key: str | None = None) -> EmployeeBlueprint:
        """Create or update a blueprint. The directory ID is immutable after creation."""
        with self._lock:
            previous = self.get(key) if key is not None else None
            raw = dict(values)
            prompt = raw.pop("prompt", previous.prompt if previous else None)
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode("utf-8")) > 65536:
                raise HarnessError("员工职责必须为 1 至 65536 字节的文本", "INVALID_EMPLOYEE")
            defaults = previous.config.model_dump() if previous else {}
            if isinstance(raw.get("model"), dict):
                raw["model"] = {**defaults.get("model", {}), **raw["model"]}
            try:
                config = EmployeeConfig.model_validate({**defaults, **raw})
            except (ValidationError, HarnessError) as error:
                raise HarnessError(str(error), "INVALID_EMPLOYEE") from error
            if key is not None and config.id != key:
                raise HarnessError("已创建的员工 ID 不能修改", "INVALID_EMPLOYEE")
            directory = self._directory(config.id)
            if previous is None and directory.exists():
                raise HarnessError(f"员工 ID「{config.id}」已存在", "EMPLOYEE_CONFLICT")
            if any(
                item.config.id != config.id and item.config.name.casefold() == config.name.casefold()
                for item in self.list()
            ):
                raise HarnessError(f"员工名称「{config.name}」已存在", "EMPLOYEE_CONFLICT")
            text = prompt.strip() + "\n"
            if previous is None:
                self.root.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix=".employee-", dir=self.root) as temp:
                    staged = Path(temp) / config.id
                    staged.mkdir()
                    (staged / "PROMPT.md").write_text(text, encoding="utf-8")
                    (staged / "employee.json").write_text(_json_text(config.model_dump()), encoding="utf-8")
                    staged.rename(directory)
            else:
                prompt_path = _physical_child(directory, "PROMPT.md")
                config_path = _physical_child(directory, "employee.json")
                _atomic_text(prompt_path, text)
                try:
                    _atomic_text(config_path, _json_text(config.model_dump()))
                except OSError:
                    _atomic_text(prompt_path, previous.prompt)
                    raise
            return EmployeeBlueprint(config=config, prompt=text)

    def delete(self, key: str) -> None:
        """Remove a blueprint while retaining project directories and session history."""
        with self._lock:
            self.get(key)
            tombstone = self.root / f".deleted-{uuid4().hex}"
            self._directory(key).rename(tombstone)
            shutil.rmtree(tombstone)

    def prepare_workspace(self, project: Path, blueprint: EmployeeBlueprint) -> Path:
        """Synchronize generated instructions and dedicated skills after selection."""
        with self._lock:
            root = _physical_child(project.resolve(strict=True), GROUP_DIRECTORY)
            workspace = _physical_child(root, blueprint.config.id)
            agents = _physical_child(workspace, ".agents")
            skills = _physical_child(agents, "skills")
            source = _physical_child(self._directory(blueprint.config.id), "skills")
            names = blueprint.config.skills or (
                sorted(child.name for child in source.iterdir() if child.is_dir()) if source.is_dir() else []
            )
            scope = blueprint.config.workspaceScope
            root.mkdir(exist_ok=True)
            ignore = _physical_child(root, ".gitignore")
            previous_ignore = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
            if "*" not in previous_ignore.splitlines():
                lines = [*previous_ignore.splitlines(), "*", ""]
                _atomic_text(ignore, chr(10).join(lines))
            workspace.mkdir(exist_ok=True)
            agents.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".employee-skills-", dir=agents) as temp:
                stage = Path(temp) / "skills"
                stage.mkdir()
                for name in names:
                    entry = _physical_child(source, employee_id(name))
                    if not _physical_child(entry, "SKILL.md").is_file():
                        raise HarnessError(f"找不到员工技能「{name}」", "INVALID_EMPLOYEE")
                    for item in entry.rglob("*"):
                        _physical_child(item.parent, item.name)
                        if not item.is_file() and not item.is_dir():
                            raise HarnessError(f"员工技能包含不支持的文件：{item}", "EMPLOYEE_PATH_UNSAFE")
                    shutil.copytree(entry, stage / name)
                previous = Path(temp) / "previous"
                if skills.exists():
                    skills.rename(previous)
                try:
                    stage.rename(skills)
                except OSError:
                    if previous.exists():
                        previous.rename(skills)
                    raise
            _atomic_text(
                _physical_child(workspace, "AGENTS.md"),
                f"# {blueprint.config.name}\n\n{blueprint.prompt.rstrip()}\n\n"
                f"项目目录：{project}\n权限范围：{scope}\n"
                "路径始终受工具权限约束。请勿访问应用源码、应用数据或其他员工目录。\n",
            )
            return workspace


class EmployeeBinding(BaseModel):
    bindingId: str = Field(default_factory=lambda: uuid4().hex)
    active: bool = True
    groupKey: str
    employeeId: str
    workspaceDir: str
    fixedSessionId: str | None = None
    sessionIds: list[str] = Field(default_factory=list)
    researchSessions: list[str] = Field(default_factory=list)
    joinedAt: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class EmployeeBindings:
    """Own the durable directory and session identities associated with a group employee."""

    def __init__(self, home: Path) -> None:
        self.path = home / "storages" / "groupchat_employees.json"
        self._lock = RLock()
        self._rows: dict[str, EmployeeBinding] = {}
        if self.path.is_file():
            for row in json.loads(self.path.read_text(encoding="utf-8"))["bindings"]:
                binding = EmployeeBinding.model_validate(row)
                self._rows[binding.bindingId] = binding

    def get(self, group: str, employee: str) -> EmployeeBinding | None:
        with self._lock:
            return next((
                row.model_copy(deep=True) for row in self._rows.values()
                if row.active and row.groupKey == group and row.employeeId == employee
            ), None)

    def for_group(self, group: str) -> list[EmployeeBinding]:
        with self._lock:
            return [row.model_copy(deep=True) for row in self._rows.values() if row.active and row.groupKey == group]

    def for_session(self, session_id: str) -> EmployeeBinding | None:
        with self._lock:
            return next((row.model_copy(deep=True) for row in self._rows.values() if session_id in row.sessionIds), None)

    def _persist(self, updated: dict[str, EmployeeBinding]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_text(
            self.path,
            _json_text({"version": 1, "bindings": [row.model_dump() for row in updated.values()]}),
        )
        self._rows = updated

    def save(self, binding: EmployeeBinding) -> None:
        with self._lock:
            self._persist({**self._rows, binding.bindingId: binding.model_copy(deep=True)})

    def leave_group(self, group: str, employee: str) -> EmployeeBinding | None:
        with self._lock:
            binding = self.get(group, employee)
            if binding is not None:
                binding.active = False
                self.save(binding)
            return binding

    def revoke_employee(self, employee: str) -> None:
        """Keep prior session identities while permanently detaching deleted blueprints."""
        with self._lock:
            updated = {
                key: row.model_copy(update={"active": False})
                for key, row in self._rows.items()
                if row.active and row.employeeId == employee
            }
            if updated:
                self._persist({**self._rows, **updated})
