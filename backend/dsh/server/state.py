"""Assembly root for the Python transport: settings, store, LLM, tools, loop.

The TypeScript Harness composes these capabilities as a Cordis plugin tree and
resolves them lazily through ``ctx.<service>``. This port keeps the seams but
assembles them once, explicitly, in :func:`build_state`, so a reader can see the
whole object graph in one place.

Deviation: no plugin tree, no ``ctx.effect()``. Registration APIs still return an
unsubscribe callable, so a capability can be withdrawn; nothing watches
``cordis.yml`` for hot reload.

Deviation: typert RPC -> REST/WS. The transport-facing consequences live in
:mod:`dsh.server.app`, :mod:`dsh.server.routes_*`, and :mod:`dsh.server.ws`; this
module only owns the object graph those routes read.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import inspect
import json
import logging
from functools import cached_property
import sys
import os
import pkgutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from pydantic import BaseModel

from dsh.contracts import (
    EndSeedData,
    HarnessError,
    LlmCallConfig,
    TextBlock,
    ToolDefinition,
    create_user_message,
    extract_text_content,
)
from dsh.attachment import AttachmentStore
from dsh.commands import SlashCommandRegistry
from dsh.core.agent_loop import AgentLoop, LoopCompaction, LoopConfig
from dsh.core.inbox import replay_inbox
from dsh.core.fork import completed_turn_prefix, fork_session as _fork_session
from dsh.core.repair import repair_open_turn
from dsh.core.session import Session, SessionStore
from dsh.core.system_prompt import SECTION_ORDERS, PromptSection, SystemPromptAssembler
from dsh.context.windows_standard import WindowsStandardContext
from dsh.context.windows_standard_prompt import WindowsStandardPromptAssembler
from dsh.credentials import CredentialStore
from dsh.tools.fsio import atomic_write_text
from dsh.goal import GoalStore, UpdateGoalTool
from dsh.goal.store import CreateGoalTool, GetGoalTool
from dsh.guard import RepeatToolReminder
from dsh.interaction import AskUserQuestionManager, AskUserQuestionTool
from dsh.jobs.activity import PresentTool
from dsh.jobs.manager import JobKillTool
from dsh.jobs.workflow import WorkflowTool
from dsh.jobs import JobListTool, JobManager, JobOutputTool, JobStopTool
from dsh.llm.deepseek import DeepSeekAdapter
from dsh.llm.mock import MockAdapter
from dsh.llm.multi_provider import MultiProviderManager
from dsh.llm.runtime import LlmRuntime
from dsh.mcp import McpManager
from dsh.tools.browser_mcp import RESOURCE_METHODS
from dsh.plan import EnterPlanModeTool, ExitPlanModeTool, PlanManager
from dsh.preset import AgentPreset, PresetRegistry
from dsh.preset.standard import load_windows_standard_tools
from dsh.runtime import Context
from dsh.plugins.personality_employees import EmployeeBindings, EmployeeCatalog, GROUP_DIRECTORY, SOURCE_ROOT
from dsh.sandbox import PermissionManager, SandboxExecutionPolicy, render_policy_context
from dsh.sandbox.roots import DirectoryAccess
from dsh.schedule import ScheduleDeliveryReceipt, ScheduleManager, ScheduleRecord, ScheduleTaskTool
from dsh.session.import_jsonl import PreparedSessionImport
from dsh.session.persistence_jsonl import JsonlSessionStore
from dsh.session.projection import (
    ProjectionCache,
    SessionProjectionRegistry,
    build_default_projections,
)
from dsh.session.title import fallback_session_title
from dsh.session.title_llm import LlmTitleProvider
from dsh.session_query import SessionSearchIndex, SqliteSessionQueryEngine
from dsh.skill import LoadSkillTool, SkillLoader, SkillTool, build_skill_pre_step_messages
from dsh.spill import SpillStore
from dsh.subagent.manager import ListAgentsTool, RelayTool, InterruptAgentTool
from dsh.team.board import TeamTaskGetTool
from dsh.subagent import (
    SUBAGENT_DELEGATION_CONTEXT,
    InvokeSubagentTool,
    SendAgentMessageTool,
    StopAgentTool,
    SubagentManager,
    SubagentRecord,
    WaitAgentTool,
    child_owned_events,
    final_assistant_text,
)
from dsh.team import (
    TEAM_COORDINATION_PROMPT,
    TEAM_TOOL_NAMES,
    TeamBoard,
    TeamTaskCreateTool,
    TeamTaskListTool,
    TeamTaskUpdateTool,
)
from dsh.terminal import TerminalManager
from dsh.tools.patch_tool import ApplyPatchTool
from dsh.tools.persistent_shell import PersistentShellManager, PersistentShellTool
from dsh.tools.pipeline import ToolPipeline
from dsh.tools.read_image import ReadImageTool
from dsh.tools.session_query import SESSION_QUERY_PROMPT_TEXT, build_session_query_tools
from dsh.tools.registry import ToolRegistry
from dsh.tools.web import (
    WebFetchTool,
    WebSearchTool,
    http_fetch_provider,
    make_deepseek_fetch_provider,
    make_deepseek_search_provider,
)
from dsh.workspace import WorkspaceFileService, WorkspaceRecord, WorkspaceStore
from .builtin_config import (
    BuiltinPluginConfig,
    load_builtin_config,
    save_builtin_config,
    update_builtin_config as merge_builtin_config,
    web_provider_catalog,
)

logger = logging.getLogger("dsh.server")

SETTINGS_FILENAME = "settings.json"
"""Settings live beside the session store, not inside it."""

SESSIONS_DIRNAME = "sessions"
"""``<home>/sessions/<sessionId>/session.v4.jsonl``, matching the TS layout."""

_UNSET = object()
_EMPLOYEE_TOOLS = frozenset({
    "read", "read_image", "glob", "grep", "write", "edit", "apply_patch",
    "skill", "load_skill", "todo_write", "groupchat_read", "groupchat_members", "groupchat_post",
})
"""Distinguishes "field omitted" from "field explicitly null" in a PUT body."""

TITLE_PROVIDER_FALLBACK = "fallback"
"""Deterministic first-prompt title derived from the user's own words."""

TITLE_PROVIDER_LLM = "llm"
"""One model call names the session instead."""

TITLE_PROVIDERS = (TITLE_PROVIDER_FALLBACK, TITLE_PROVIDER_LLM)
"""Accepted ``titleProvider`` values."""

DEFAULT_CONTEXT_LIMIT_TOKENS = 524_288
"""Window compaction budgets against, regardless of what the model advertises.

``deepseek-flash`` declares 1,048,576 and pricing is linear in prompt tokens, so
running the full window makes every late-turn request pay for a million tokens of
history. Half of it keeps the same model while halving the per-request cost; the
pressure threshold scales with it (80% of 512K rather than of 1M).
"""

COMPACTION_UNAVAILABLE_MESSAGE = "compaction engine is not configured"
"""Failure text used by every compaction-dependent endpoint before assembly."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@dataclass
class Settings:
    """The runtime knobs one process reads at startup and settings PUT mutates.

    :param provider: registered adapter id used for new sessions.
    :param model: provider model id used for new sessions.
    :param apiKey: DeepSeek credential; never echoed unmasked over the wire.
    :param temperature: sampling temperature, or ``None`` for the adapter default.
    :param maxTokens: output-token ceiling, or ``None`` for the adapter default.
    :param cwd: working directory new sessions inherit.
    :param titleProvider: ``fallback`` for the deterministic first-prompt title, or
        ``llm`` to ask the conversation's route for one.
    :param contextLimitTokens: ceiling on the window compaction budgets against.
        A model may advertise more; the lower value wins, so a 1M-token model can
        be run as a 512K one and pay for what it actually sends.
    """

    provider: str = "deepseek"
    model: str = "deepseek-flash"
    reasoningEffort: str | None = None
    apiKey: str | None = None
    temperature: float | None = None
    maxTokens: int | None = None
    cwd: str | None = None
    titleProvider: str = TITLE_PROVIDER_FALLBACK
    contextLimitTokens: int = DEFAULT_CONTEXT_LIMIT_TOKENS

    def call_config(self) -> LlmCallConfig:
        """Project settings into the per-request call configuration.

        :returns: a call config carrying provider, model, and sampling knobs.
        """
        return LlmCallConfig(
            provider=self.provider,
            model=self.model,
            reasoningEffort=self.reasoningEffort,
            temperature=self.temperature,
            maxTokens=self.maxTokens,
        )

    def to_json(self) -> dict[str, Any]:
        """Serialize for ``<home>/settings.json``.

        :returns: camelCase JSON fields, omitting unset values.
        """
        raw: dict[str, Any] = {
            "provider": self.provider,
            "model": self.model,
            "reasoningEffort": self.reasoningEffort,
            "apiKey": self.apiKey,
            "temperature": self.temperature,
            "maxTokens": self.maxTokens,
            "cwd": self.cwd,
            "titleProvider": self.titleProvider,
            "contextLimitTokens": self.contextLimitTokens,
        }
        return {key: value for key, value in raw.items() if value is not None}

    @classmethod
    def from_json(cls, raw: Any) -> Settings:
        """Read stored settings, ignoring fields this build does not know.

        :param raw: decoded ``settings.json`` content.
        :returns: settings with defaults for missing or mistyped fields.
        """
        if not isinstance(raw, dict):
            return cls()
        settings = cls()
        for name in ("provider", "model", "cwd"):
            value = raw.get(name)
            if isinstance(value, str):
                setattr(settings, name, value)
        reasoning_effort = raw.get("reasoningEffort")
        if isinstance(reasoning_effort, str) and reasoning_effort.strip():
            settings.reasoningEffort = reasoning_effort.strip()
        api_key = raw.get("apiKey")
        if isinstance(api_key, str):
            settings.apiKey = api_key
        temperature = raw.get("temperature")
        if isinstance(temperature, (int, float)) and not isinstance(temperature, bool):
            settings.temperature = float(temperature)
        max_tokens = raw.get("maxTokens")
        if isinstance(max_tokens, int) and not isinstance(max_tokens, bool):
            settings.maxTokens = max_tokens
        title_provider = raw.get("titleProvider")
        if title_provider in TITLE_PROVIDERS:
            settings.titleProvider = title_provider
        limit = raw.get("contextLimitTokens")
        if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
            settings.contextLimitTokens = limit
        return settings


def default_home() -> Path:
    """Resolve the isolated process data directory for ``dsh-fastapi-vue3``.

    Intentionally ignores the official ``DSH_HOME`` environment variable so this
    replica never writes into or corrupts a co-installed official DSH home.

    :returns: ``$DSH_FASTAPI_HOME`` when set, otherwise ``<project-root>/.dsh-home``.
    """
    configured = os.environ.get("DSH_FASTAPI_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    # backend/dsh/server/state.py -> parents[3] is the dsh-fastapi-vue3 repo root.
    return (Path(__file__).resolve().parents[3] / ".dsh-home").resolve()


def load_settings(home: Path) -> Settings:
    """Read ``<home>/settings.json``, tolerating absence and corruption.

    :param home: the process data directory.
    :returns: stored settings, or defaults when the file is missing or unreadable.
    """
    path = home / SETTINGS_FILENAME
    if not path.is_file():
        return Settings()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        logger.warning("ignoring unreadable %s: %s", path, error)
        return Settings()
    return Settings.from_json(raw)


def save_settings(home: Path, settings: Settings) -> None:
    """Persist settings, creating the data directory when needed.

    :param home: the process data directory.
    :param settings: settings to write.
    """
    home.mkdir(parents=True, exist_ok=True)
    path = home / SETTINGS_FILENAME
    atomic_write_text(path, json.dumps(settings.to_json(), indent=2) + "\n", mode=0o600)


def mask_secret(secret: str | None) -> str | None:
    """Mask a credential for display.

    :param secret: stored credential, or ``None``.
    :returns: ``None`` when unset, else a masked rendering keeping the tail.
    """
    if not secret:
        return None
    if len(secret) <= 8:
        return "***"
    return f"{secret[:3]}…{secret[-4:]}"


def is_masked_secret(value: str) -> bool:
    """Recognize a value that is a mask rather than a replacement credential.

    :param value: the ``apiKey`` field from a settings update.
    :returns: ``True`` when the client echoed the mask back unchanged.
    """
    return "*" in value or "…" in value


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def dump_any(value: Any) -> Any:
    """Serialize one contract object into lossless JSON data.

    :param value: a pydantic model, dataclass, mapping, sequence, or scalar.
    :returns: JSON-serializable data with ``None`` fields dropped.
    """
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True, by_alias=True)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            key: dump_any(item)
            for key, item in dataclasses.asdict(value).items()
            if item is not None
        }
    if isinstance(value, dict):
        return {key: dump_any(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [dump_any(item) for item in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump(mode="json", exclude_none=True, by_alias=True)
    return value


def _event_type(event: Any) -> str:
    """Read an event discriminator from a model or a decoded record.

    :param event: one session event.
    :returns: its ``type`` string, or ``""``.
    """
    if isinstance(event, dict):
        candidate = event.get("type")
    else:
        candidate = getattr(event, "type", None)
    return candidate if isinstance(candidate, str) else ""


def _event_data(event: Any, name: str, fallback: Any) -> Any:
    """Read one payload field from an event without assuming its model class.

    :param event: one session event.
    :param name: payload field to read.
    :param fallback: value returned when the field is absent.
    :returns: the payload field value, or ``fallback``.
    """
    data = event.get("data") if isinstance(event, dict) else getattr(event, "data", None)
    if isinstance(data, dict):
        return data.get(name, fallback)
    return getattr(data, name, fallback)


# ---------------------------------------------------------------------------
# Downstream construction
# ---------------------------------------------------------------------------


def _construct(factory: Callable[..., Any], *args: Any, **values: Any) -> Any:
    """Instantiate a downstream class with only the parameters it declares.

    The sibling modules are ported in parallel against ``docs/02``; this helper
    keeps the assembly root readable while tolerating a constructor that declares
    fewer keywords than the contract lists.

    :param factory: the class or factory to call.
    :param args: positional arguments always forwarded.
    :param values: candidate keyword arguments, filtered by the signature.
    :returns: the constructed object.
    """
    try:
        parameters = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        parameters = {}
    accepts_any = not parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )
    kwargs = {
        key: value
        for key, value in values.items()
        if value is not None and (accepts_any or key in parameters)
    }
    try:
        return factory(*args, **kwargs)
    except TypeError:
        if not kwargs:
            raise
        logger.warning(
            "%s rejected the contract keyword arguments %s; retrying with defaults",
            getattr(factory, "__name__", factory),
            sorted(kwargs),
        )
        return factory(*args)


_SKIPPED_TOOL_MODULES = frozenset(
    {"registry", "pipeline", "base", "schema", "presentation", "render"}
)
"""Tool-package submodules that declare the seam instead of tools."""


def _tool_modules() -> Iterable[Any]:
    """Enumerate candidate tool modules inside ``dsh.tools``.

    :returns: module info records for submodules that may declare tools.
    """
    package = importlib.import_module("dsh.tools")
    search_path = getattr(package, "__path__", None)
    if search_path is None:
        return ()
    return [
        info
        for info in pkgutil.iter_modules(search_path)
        if not info.name.startswith("_") and info.name not in _SKIPPED_TOOL_MODULES
    ]


def _tools_from_module(module: Any) -> list[ToolDefinition]:
    """Collect tool declarations from one module.

    Supports the three shapes the tool package may expose: a module-level
    ``TOOLS`` list, a ``create_tools()``/``default_tools()`` factory, or bare
    zero-argument :class:`ToolDefinition` subclasses.

    :param module: a ``dsh.tools`` submodule.
    :returns: ready-to-register tool instances.
    """
    declared = getattr(module, "TOOLS", None)
    if isinstance(declared, (list, tuple)):
        return [tool for tool in declared if isinstance(tool, ToolDefinition)]
    for factory_name in ("create_tools", "default_tools", "build_tools"):
        factory = getattr(module, factory_name, None)
        if not callable(factory):
            continue
        try:
            produced = factory()
        except TypeError:
            continue
        if isinstance(produced, (list, tuple)):
            return [tool for tool in produced if isinstance(tool, ToolDefinition)]
    discovered: list[ToolDefinition] = []
    for _, candidate in inspect.getmembers(module, inspect.isclass):
        if candidate is ToolDefinition or not issubclass(candidate, ToolDefinition):
            continue
        if candidate.__module__ != module.__name__:
            continue
        if getattr(candidate, "__abstractmethods__", None):
            continue
        try:
            instance = candidate()
        except TypeError:
            logger.warning("tool class %s needs constructor arguments; skipped", candidate.__name__)
            continue
        if getattr(instance, "name", ""):
            discovered.append(instance)
    return discovered


def discover_tools(warnings: list[str]) -> list[ToolDefinition]:
    """Collect every registered tool, preferring the package aggregate.

    :param warnings: sink for modules that could not be imported, reported to the
        caller instead of aborting the whole server.
    :returns: deduplicated tool instances in declaration order.
    """
    package = importlib.import_module("dsh.tools")
    tools = _tools_from_module(package)
    if not tools:
        for info in _tool_modules():
            module_name = f"dsh.tools.{info.name}"
            try:
                module = importlib.import_module(module_name)
            except Exception as error:  # noqa: BLE001 - one broken tool must not sink the server
                warnings.append(f"{module_name}: {error}")
                logger.warning("tool module %s failed to import: %s", module_name, error)
                continue
            tools.extend(_tools_from_module(module))
    unique: dict[str, ToolDefinition] = {}
    for tool in tools:
        unique.setdefault(tool.name, tool)
    return list(unique.values())


def _provider_ids(llm: LlmRuntime) -> list[str]:
    """List registered provider ids without depending on their model classes.

    :param llm: the LLM runtime.
    :returns: provider ids in registration order.
    """
    providers: list[str] = []
    for provider in llm.list_providers():
        identifier = provider.get("id") if isinstance(provider, dict) else getattr(provider, "id", None)
        if isinstance(identifier, str) and identifier:
            providers.append(identifier)
    return providers


def _model_rows(llm: LlmRuntime) -> list[dict[str, Any]]:
    """List registered models as wire-ready rows.

    :param llm: the LLM runtime.
    :returns: one row per model with ``provider`` and ``id``.
    """
    return [dump_any(model) for model in llm.list_models()]


# ---------------------------------------------------------------------------
# App state
# ---------------------------------------------------------------------------


class AppState:
    """Everything the HTTP routes and the session stream need.

    :param home: process data directory holding ``settings.json`` and sessions.
    :param settings: effective runtime settings.
    :param store: session persistence provider.
    :param llm: adapter registry and normalization layer.
    :param registry: tool definitions offered to the model.
    :param pipeline: tool execution pipeline.
    :param prompt: system-prompt assembler.
    :param loop: agent loop factory and live-agent lookup.
    :param config: loop configuration shared by every agent this process creates.
    """

    def __init__(
        self,
        *,
        home: Path,
        settings: Settings,
        attachments: AttachmentStore,
        credentials: CredentialStore,
        multi_providers: MultiProviderManager,
        store: SessionStore,
        llm: LlmRuntime,
        registry: ToolRegistry,
        pipeline: ToolPipeline,
        prompt: SystemPromptAssembler,
        loop: AgentLoop,
        config: LoopConfig,
    ) -> None:
        self.home = home
        self.settings = settings
        self.store = store
        self.llm = llm
        self.browser = None
        self.registry = registry
        self.pipeline = pipeline
        self.prompt = prompt
        self.loop = loop
        self.config = config
        self.adapters: dict[str, Any] = {}
        self.warnings: list[str] = []
        self.meter: Any | None = None
        self.engine: Any | None = None
        self.pruner: Any | None = None
        self.compaction: LoopCompaction | None = None
        self.title_provider: Any | None = None
        self.ctx: Context = Context(label="dsh-host")
        self.projections: SessionProjectionRegistry = build_default_projections(
            cache=ProjectionCache(home / "storages" / "session_projcache")
        )
        self.credentials = credentials
        self.multi_providers = multi_providers
        self.workspaces: WorkspaceStore = WorkspaceStore(home)
        self.workspace_files: WorkspaceFileService = WorkspaceFileService()
        self.terminals: TerminalManager = TerminalManager()
        self.persistent_shells: PersistentShellManager = PersistentShellManager()
        self.spill: SpillStore = SpillStore(home / "spills")
        self.repeat_guard: RepeatToolReminder = RepeatToolReminder()
        self.permissions: PermissionManager = PermissionManager(home=home)
        self.ask_user: AskUserQuestionManager = AskUserQuestionManager()
        self.plan_manager: PlanManager = PlanManager(home)
        self.commands: SlashCommandRegistry = SlashCommandRegistry()
        self.attachments = attachments
        self.ptc_workers: set[Any] = set()
        self.workflow_members: set[str] = set()
        self.jobs: JobManager = JobManager()
        self.jobs.session = self.session
        self.jobs.notify = self._job_notice
        self.jobs.steered = lambda sid: any(m.source.kind == "user" for m in self.agent_for(sid).inbox.next_step)
        self.subagents: SubagentManager = SubagentManager()
        self.builtin_config: BuiltinPluginConfig = load_builtin_config(home)
        self.team: TeamBoard = TeamBoard(home)
        self.goals: GoalStore = GoalStore(home)
        self.schedules: ScheduleManager = ScheduleManager(home)
        self.skills: SkillLoader = SkillLoader(home)
        self.presets: PresetRegistry = PresetRegistry()
        self.windows_standard_tools = load_windows_standard_tools(registry)
        for tools, name in ((registry, "bash"), (self.windows_standard_tools, "pwsh")):
            if tools and (tool := tools.resolve(name)):
                tool.jobs = self.jobs
        self._windows_standard_context = None
        if self.windows_standard_tools is not None:
            self._windows_standard_context = WindowsStandardContext(home, self.projections)
            self.windows_standard_tools.register(SkillTool(self._windows_standard_context.skills))
            self.windows_standard_tools.register(LoadSkillTool(self._windows_standard_context.skills))
        self.mcp: McpManager = McpManager(home, attachment_store=self.attachments)
        self.mcp.host = self
        self._agents: dict[str, Any] = {}
        self._sessions: dict[str, Session] = {}
        self._bridged_sessions: set[str] = set()
        self.search_index: SessionSearchIndex = SessionSearchIndex(
            home,
            store=store if isinstance(store, JsonlSessionStore) else None,
            live_provider=self._live_sessions_list,
        )
        self.session_query: SqliteSessionQueryEngine = self.search_index.engine
        self.ctx.provide("sessions", store)
        self.ctx.provide("llm", llm)
        self.ctx.provide("tools", registry)
        self.ctx.provide("pipeline", pipeline)
        self.ctx.provide("prompt", prompt)
        self.ctx.provide("agentLoop", loop)
        self.ctx.provide("sessionProjections", self.projections)
        self.ctx.provide("credentials", self.credentials)
        self.ctx.provide("multiProviders", self.multi_providers)
        self.ctx.provide("workspaces", self.workspaces)
        self.ctx.provide("workspaceFiles", self.workspace_files)
        self.ctx.provide("terminals", self.terminals)
        self.ctx.provide("persistentShells", self.persistent_shells)
        self.ctx.provide("spill", self.spill)
        self.ctx.provide("repeatGuard", self.repeat_guard)
        self.ctx.provide("permissions", self.permissions)
        self.ctx.provide("askUser", self.ask_user)
        self.ctx.provide("planManager", self.plan_manager)
        self.ctx.provide("commands", self.commands)
        self.ctx.provide("attachments", self.attachments)
        self.ctx.provide("jobs", self.jobs)
        self.ctx.provide("subagents", self.subagents)
        self.ctx.provide("team", self.team)
        self.ctx.provide("goals", self.goals)
        self.ctx.provide("schedules", self.schedules)
        self.ctx.provide("skills", self.skills)
        self.ctx.provide("presets", self.presets)
        self.ctx.provide("mcp", self.mcp)
        self.ctx.provide("searchIndex", self.search_index)
        self.ctx.provide("sessionQuery", self.session_query)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._pending: dict[str, bool] = {}
        self.permissions.set_session_resolver(self._resolve_session_for_permissions)
        self.team.set_root_resolver(self.root_session_id)
        self.team.resolve_member = self.resolve_member
        self.subagents.root_resolver = self.root_session_id
        if callable(getattr(self.pipeline, "set_policy_gate", None)):
            self.pipeline.set_policy_gate(self._enforce_tool_policy)
        if callable(getattr(self.loop, "set_session_hooks", None)):
            self.loop.set_session_hooks(
                tool_filter=self._filter_session_tools,
                dynamic_prompt_provider=self._session_dynamic_prompt_sections,
                pre_step_provider=self._pre_step_messages,
            )
        self._attach_subagent_runtime()
        self.apply_builtin_config()
        self.schedules.set_callback(self._deliver_schedule)

    def schedule_delivery_pending(self, record: ScheduleRecord) -> bool:
        """Check for an in-flight delivery from this task in its fixed target."""
        if record.targetKind == "new" or not record.sessionId:
            return False
        session = self.session(record.sessionId)

        def from_schedule(message: Any) -> bool:
            return message.source.kind == "schedule" and message.source.scheduleId == record.id

        task = self._tasks.get(session.id)
        if task is None or task.done():
            # A stopped session's parked inbox can be woken by a new delivery.
            return False
        queues, claims = replay_inbox(session.events)
        if any(from_schedule(message) for message in (*queues["next-turn"], *queues["next-step"], *claims)):
            return True
        for event in reversed(session.events):
            if event.type in ("turn/start", "turn/end"):
                break
            if event.type == "user/message" and from_schedule(event.data):
                return True
        return False

    async def _deliver_schedule(self, record: ScheduleRecord) -> ScheduleDeliveryReceipt:
        """Deliver a fired schedule reminder into its target or newly created session."""
        if record.targetKind in ("session", "new_once") and record.sessionId.strip():
            target_session = self.session(record.sessionId.strip())
        else:
            fallback_title = record.title or f"[定时任务] {record.prompt.strip().splitlines()[0][:48]}"
            target_session = self.create_session(
                cwd=record.cwd or self.settings.cwd,
                title=fallback_title,
                agent_preset=record.agentPreset,
            )
            if record.targetKind == "new_once":
                self.schedules.bind_new_session(record, target_session.id)

        msg = create_user_message(
            [TextBlock(text=record.prompt)],
            source={"kind": "schedule", "scheduleId": record.id},
        )
        self.enqueue(target_session.id, msg)
        await self.flush_session(target_session)
        delivered_at = int(__import__("time").time() * 1000)
        receipt = ScheduleDeliveryReceipt(
            messageId=msg.id,
            targetSessionId=target_session.id,
            scheduledAt=record.nextRunAt or delivered_at,
            deliveredAt=delivered_at,
        )
        self.ctx.emit(
            "schedules/delivered",
            {
                "scheduleId": record.id,
                "targetSessionId": target_session.id,
                "messageId": msg.id,
                "deliveredAt": delivered_at,
            },
        )
        return receipt

    # -- permissions, plan mode & agent-team policy gates -----------------

    def root_session_id(self, session_id: str) -> str:
        """Resolve ``session_id`` up the ``parentSession`` chain to its owning root session."""
        current = session_id
        seen: set[str] = {current}
        for _ in range(16):
            try:
                sess = self.session(current)
            except Exception:  # noqa: BLE001 - unpersisted or synthetic session ids resolve to self
                break
            if sess.header.origin != "subagent":
                break
            parent = getattr(sess.header, "parentSession", None)
            if not isinstance(parent, str) or not parent or parent in seen:
                break
            seen.add(parent)
            current = parent
        return current

    def _is_subagent_session(self, session_id: str) -> bool:
        """Return ``True`` when ``session_id`` is a delegated child subagent session."""
        try:
            sess = self.session(session_id)
        except Exception:  # noqa: BLE001 - synthetic ids are treated as interactive root sessions
            return False
        return getattr(sess.header, "origin", None) == "subagent"

    def is_team_mode_enabled(self, session_id: str) -> bool:
        """Return whether Agent Team Collaboration Mode is active for ``session_id``."""
        return self.team.is_mode_enabled(session_id)

    def set_team_mode(self, session_id: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable Agent Team Collaboration Mode on ``session_id``'s root session."""
        return self.team.set_mode_enabled(session_id, enabled)

    def _session_preset(self, session: Session) -> AgentPreset | None:
        """Resolve the registered :class:`AgentPreset` active on ``session``, if any."""
        selected = session.last_event_of("agent-preset/selected")
        preset_id = selected.data.agentPreset if selected else session.header.agentPreset
        if not isinstance(preset_id, str) or not preset_id.strip():
            return None
        try:
            return self.presets.get(preset_id.strip())
        except HarnessError:
            # An unloaded preset must not silently reopen the unrestricted host tool set.
            return AgentPreset(id=preset_id, name=preset_id, description="", systemPrompt="",
                               builtin=False, allowedTools=(), allowMcpTools=False, allowSkills=False)

    def record_web_listener(self, server: tuple[str, int] | None, scheme: str) -> None:
        """Publish the live address of the mounted Web GUI to the Standard context."""
        if self._windows_standard_context is not None:
            self._windows_standard_context.record_web_listener(server, scheme)

    def uses_windows_standard_context(self, session: Session) -> bool:
        """Return whether this session uses the Windows Standard request contributors."""
        preset = self._session_preset(session)
        employee_scope = getattr(self, "_is_employee_directory", None)
        return (
            self._windows_standard_context is not None
            and preset is not None and preset.id == "standard"
            and not (employee_scope is not None and employee_scope(session))
        )

    @cached_property
    def personality_employees(self) -> EmployeeCatalog:
        return EmployeeCatalog()

    @cached_property
    def employee_bindings(self) -> EmployeeBindings:
        return EmployeeBindings(self.home)

    @staticmethod
    def _is_employee_directory(session: Session) -> bool:
        cwd = session.header.cwd
        return bool(cwd and GROUP_DIRECTORY in (part.casefold() for part in Path(cwd).parts))

    def _employee_access(self, session: Session) -> DirectoryAccess:
        binding = self.employee_bindings.for_session(session.id)
        if binding is None or not binding.active:
            raise HarnessError("会话没有有效的个性员工绑定", "EMPLOYEE_NOT_BOUND")
        employee = self.personality_employees.get(binding.employeeId).config
        if not employee.enabled:
            raise HarnessError(f"个性员工「{employee.name}」当前未启用", "EMPLOYEE_DISABLED")
        owner = self.registered_workspace_for_cwd(session.header.cwd)
        if owner is None or owner.id != binding.groupKey:
            raise HarnessError("员工所属项目工作区已不可用", "WORKSPACE_REQUIRED")
        project = Path(owner.rootPath).resolve(strict=True)
        expected = project / GROUP_DIRECTORY / employee.id
        if (
            Path(binding.workspaceDir) != expected
            or Path(session.header.cwd or "") != expected
            or expected.resolve(strict=True) != expected
        ):
            raise HarnessError("员工会话目录与已登记路径不一致", "EMPLOYEE_PATH_UNSAFE")
        write_root = project if employee.workspaceScope == "write_project" else expected
        if employee.permissionPreset == "read-only" or session.id in binding.researchSessions:
            write_root = None
        return DirectoryAccess(
            employee=expected,
            read_root=expected if employee.workspaceScope == "isolated" else project,
            write_root=write_root,
            protected=(SOURCE_ROOT, self.home.resolve(), self.personality_employees.root),
        )

    def _is_tool_allowed_by_preset(self, session: Session, tool_name: str) -> tuple[bool, str | None]:
        """Check whether the session's tool restrictions permit this tool."""
        if self._is_employee_directory(session) and tool_name not in _EMPLOYEE_TOOLS:
            return False, f'工具「{tool_name}」在个性员工会话中不可用'
        preset = self._session_preset(session)
        if preset is None:
            return True, None
        if (
            preset.id == "standard"
            and self.windows_standard_tools is not None
            and tool_name in self.windows_standard_tools.excluded
        ):
            return False, f'Tool "{tool_name}" is not available under Windows Standard.'
        if preset.allowedTools is not None and tool_name not in preset.allowedTools:
            return (
                False,
                f'Tool "{tool_name}" is not available under agent preset "{preset.id}".',
            )
        if not preset.allowMcpTools and (tool_name.startswith("mcp__") or tool_name in RESOURCE_METHODS):
            return (
                False,
                f'MCP tool "{tool_name}" is disabled under agent preset "{preset.id}".',
            )
        if not preset.allowSkills and tool_name in ("skill", "load_skill"):
            return (
                False,
                f'Skill tool "{tool_name}" is disabled under agent preset "{preset.id}".',
            )
        return True, None

    def _build_session_prompt_assembler(
        self,
        session: Session,
        extra_sections: Iterable[PromptSection] = (),
    ) -> SystemPromptAssembler:
        """Build a session-scoped :class:`SystemPromptAssembler` honoring its preset."""
        preset = self._session_preset(session)
        workdir = session.header.cwd or self.settings.cwd or str(Path.cwd())
        standard_context = self._windows_standard_context
        if standard_context is not None and self.uses_windows_standard_context(session):
            return WindowsStandardPromptAssembler(
                cwd=workdir,
                sections=tuple(extra_sections),
                include_environment=False,
                host_sections=lambda: self.prompt.sections,
                policy_sections=lambda: self._windows_standard_policy_sections(session),
                has_web_surface=standard_context.has_web_surface,
            )
        if self._is_employee_directory(session):
            return SystemPromptAssembler(
                cwd=workdir,
                sections=tuple(extra_sections),
                include_environment=True,
                include_agent_instructions=False,
            )
        if preset is None:
            extras = list(extra_sections)
            if not extras:
                return self.prompt
            combined = list(getattr(self.prompt, "sections", ()) or ()) + extras
            return SystemPromptAssembler(
                cwd=workdir,
                sections=combined,
                include_environment=getattr(self.prompt, "include_environment", True),
                include_agent_instructions=getattr(self.prompt, "include_agent_instructions", False),
            )

        sections: list[PromptSection] = []
        if preset.completePrompt:
            sections.append(
                PromptSection(
                    "harness:identity",
                    SECTION_ORDERS["harness:identity"],
                    preset.systemPrompt.strip(),
                )
            )
        else:
            sections.extend(getattr(self.prompt, "sections", ()) or ())
            if preset.systemPrompt.strip():
                sections.append(
                    PromptSection("preset:persona", -900, preset.systemPrompt.strip())
                )
        sections.extend(extra_sections)
        return SystemPromptAssembler(
            cwd=workdir,
            sections=sections,
            include_environment=preset.includeRuntimeContext,
            include_agent_instructions=False,
        )

    def _filter_session_tools(self, session: Session, schemas: list[Any]) -> list[Any]:
        """Apply session preset allowlists and Agent Team Mode tool gating."""
        team_enabled = self.team.is_mode_enabled(session.id)
        filtered: list[Any] = []
        for entry in schemas:
            name = (
                entry.get("name")
                if isinstance(entry, dict)
                else getattr(entry, "name", None)
            )
            if name is None and isinstance(entry, dict):
                fn = entry.get("function")
                if isinstance(fn, dict):
                    name = fn.get("name")
            if isinstance(name, str):
                if (name.startswith("mcp__") or name in RESOURCE_METHODS) and not self.mcp.allowed(name, session):
                    continue
                if self.browser and name in self.browser.tool_names and not self.browser.visible(session):
                    continue
                allowed, _ = self._is_tool_allowed_by_preset(session, name)
                if not allowed:
                    continue
                if not team_enabled and name in TEAM_TOOL_NAMES:
                    continue
                if name == "web_search" and self.builtin_config.webSearch.searchProvider == "disabled":
                    continue
                if name == "web_fetch" and self.builtin_config.webSearch.fetchProvider == "disabled":
                    continue
            filtered.append(entry)
        return filtered

    def _windows_standard_policy_sections(self, session: Session) -> list[PromptSection]:
        """Render the active policy plugins into the Standard system prompt order."""
        sections: list[PromptSection] = []
        plan = self.plan_manager.get_state(session.id)
        if plan.get("active"):
            path = plan.get("planPath") or "plan.md"
            sections.append(PromptSection(
                "plan:policy", 500,
                "You are in plan mode. Stay in plan mode until the user approves your plan through exit_plan_mode "
                "or switches the session mode. Explore first using read-only tools. "
                f"Only edits to the current plan file ({path}) are permitted before approval.",
            ))
        if self.team.is_mode_enabled(session.id):
            sections.append(PromptSection("agent-team:policy", 600, TEAM_COORDINATION_PROMPT))
        return sections

    def _session_dynamic_prompt_sections(self, session: Session) -> list[str]:
        """Inject active permission policy, plan-mode status, and team collaboration guidance."""
        browser_sections = self.mcp.prompt(session) + (self.browser.prompt(session) if self.browser else [])
        if getattr(self, "plugins", None) and not self._is_employee_directory(session):
            browser_sections.extend(self.plugins.prompt_sections(session))
        if self.uses_windows_standard_context(session):
            return browser_sections
        if self._is_employee_directory(session):
            try:
                access = self._employee_access(session)
                instructions = access.check(access.employee / "AGENTS.md").read_text(encoding="utf-8")
            except (HarnessError, OSError, UnicodeError) as error:
                return [f"个性员工目录不可用：{error}。工具权限已关闭。"]
            return [instructions, f"本次可读目录：{access.read_root}。可写目录：{access.write_root or '无'}。"]
        sections: list[str] = browser_sections
        preset = self._session_preset(session)
        if preset is None or preset.includeRuntimeContext:
            perm_preset = self.permissions.get_preset(session.id, session=session)
            sections.append(
                render_policy_context(
                    perm_preset,
                    session.header.cwd,
                    self.permissions.get_additional_writable_roots(session.id),
                )
            )
        plan_state = self.plan_manager.get_state(session.id)
        if plan_state.get("active"):
            plan_path = plan_state.get("planPath") or "plan.md"
            sections.append(
                f"Plan Mode is ACTIVE. Only read-only exploration and edits to the plan file "
                f"({plan_path}) are permitted until the plan is approved."
            )
        if self.team.is_mode_enabled(session.id) and (
            preset is None or preset.allowedTools is None
        ):
            sections.append(TEAM_COORDINATION_PROMPT)
        if (
            self.registry.resolve("session_search") is not None
            and self._is_tool_allowed_by_preset(session, "session_search")[0]
        ):
            sections.append(SESSION_QUERY_PROMPT_TEXT)
        return sections

    def _pre_step_messages(self, session: Session, claimed_messages: list[Any]) -> list[Any]:
        """Inject durable ``skill-catalog`` updates and ``/<skill>`` instructions before a step."""
        if self.uses_windows_standard_context(session):
            return []
        access = None
        if self._is_employee_directory(session):
            try:
                access = self._employee_access(session)
            except (HarnessError, OSError):
                return []
        tool_visible = (
            self.registry.resolve("skill") is not None
            and self._is_tool_allowed_by_preset(session, "skill")[0]
        )
        messages = build_skill_pre_step_messages(
            self.skills,
            session,
            claimed_messages,
            tool_visible=tool_visible,
            allowed=access.allows if access is not None else None,
        )

        goal = self.goals.context(session.id)
        if claimed_messages and goal:
            messages.append(create_user_message(
                [TextBlock(text=goal)],
                source={"kind": "runtime-context", "form": "snapshot",
                        "sections": [{"name": "goal:current", "text": goal}]},
            ))
        return messages

    def _live_sessions_list(self) -> list[Session]:
        """Collect all currently live Session instances across store and AppState."""
        live: dict[str, Session] = {}
        for attr in ("_live", "_sessions", "_cache"):
            mapping = getattr(self.store, attr, None)
            if isinstance(mapping, dict):
                for sid, sess in mapping.items():
                    if isinstance(sid, str) and sess is not None:
                        live[sid] = sess
        live.update(self._sessions)
        return list(live.values())

    def _resolve_session_for_permissions(self, session_id: str) -> Session | None:
        """Resolve one live session for permission/approval event logging without raising."""
        if not session_id:
            return None
        cached = self._sessions.get(session_id)
        if cached is not None:
            return cached
        try:
            return self.session(session_id)
        except Exception:  # noqa: BLE001 - synthetic sessions have no durable log
            return None

    async def _enforce_tool_policy(
        self,
        tool: Any,
        parsed: dict[str, Any],
        exec_ctx: Any,
    ) -> str | None:
        """Enforce preset allowlists, team-mode gating, plan mode, and attach sandbox policy.

        Mirrors official DSH: plan mode and preset/team gates reject before
        dispatch; file and shell sandbox enforcement plus explicit
        ``sandbox_permissions`` + ``justification`` escalation run inside the
        enforcing tool capabilities under the session's resolved
        :class:`SandboxExecutionPolicy`.
        """
        session_id = str(getattr(exec_ctx, "session_id", ""))
        tool_name = str(getattr(tool, "name", ""))

        sess: Session | None = None
        if session_id:
            sess = self._resolve_session_for_permissions(session_id)
            if sess is not None:
                allowed, deny_reason = self._is_tool_allowed_by_preset(sess, tool_name)
                if not allowed:
                    return deny_reason

        if tool_name in TEAM_TOOL_NAMES and not self.team.is_mode_enabled(session_id):
            return (
                f'Tool "{tool_name}" is unavailable because Agent Team Collaboration Mode is disabled '
                "for this session. Ask the user to enable 智能体团队协作 if shared team task tracking is needed."
            )

        plan_state = self.plan_manager.get_state(session_id)
        plan_mode = bool(plan_state.get("active"))
        plan_path = plan_state.get("planPath") or plan_state.get("path")
        evaluation = self.permissions.evaluate_policy(
            session_id,
            tool_name,
            parsed,
            plan_mode=plan_mode,
            plan_path=plan_path,
            cwd=getattr(exec_ctx, "cwd", None),
        )
        if evaluation.outcome == "deny":
            return evaluation.reason or f'Tool "{tool_name}" is denied by active policy.'

        workspace_root = str(
            getattr(exec_ctx, "cwd", None)
            or (sess.header.cwd if sess is not None and sess.header.cwd else None)
            or self.settings.cwd
            or "."
        )
        access = None
        if sess is not None and self._is_employee_directory(sess):
            try:
                access = self._employee_access(sess)
            except (HarnessError, OSError) as error:
                return str(error)
            exec_ctx.cwd = workspace_root = str(access.employee)
        mode = self.permissions.get_preset(session_id, session=sess)
        if access is not None:
            mode = "read-only" if access.write_root is None or mode == "read-only" else "workspace-write"
            if mode == "read-only" and access.write_root is not None:
                access = DirectoryAccess(access.employee, access.read_root, None, access.protected)
        allowed_exact = (str(plan_path),) if (plan_mode and plan_path) else ()
        exec_ctx.sandbox_policy = SandboxExecutionPolicy(
            mode=mode,
            workspace_root=workspace_root,
            additional_writable_roots=self.permissions.get_additional_writable_roots(session_id),
            session_id=session_id or None,
            allowed_exact_paths=allowed_exact,
            directory_access=access,
        )
        exec_ctx.permissions = self.permissions
        exec_ctx.session = sess

        # Generic plugin pre-execute waterfall gate (zero-cost no-op when no plugin subscribes).
        plugin_verdict = await self.ctx.waterfall(
            "tools/pre-execute",
            {
                "sessionId": session_id,
                "session": sess,
                "tool": tool,
                "toolName": tool_name,
                "args": parsed,
                "execCtx": exec_ctx,
            },
            terminal=lambda _payload: None,
        )
        if isinstance(plugin_verdict, str) and plugin_verdict.strip():
            return plugin_verdict.strip()
        return None

    # -- sessions ---------------------------------------------------------

    def session(self, session_id: str) -> Session:
        """Load one session, refusing unknown ids with the documented code.

        The instance is cached here as well as in the store, so every route, the
        session stream, and the background turn project the same object without a
        disk read per request. A session owns its event feed and its persistence
        writer, so sharing the instance is what keeps both attached.

        :param session_id: session to load.
        :returns: the session, shared by every request in this process.
        :raises SessionNotFoundError: when the store has no such session.
        """
        cached = self._sessions.get(session_id)
        if cached is not None:
            return cached
        loaded = self.store.get(session_id)
        self._sessions[session_id] = loaded
        self._attach_session_hooks(loaded)
        return loaded

    def list_sessions(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        include_subagents: bool = False,
    ) -> list[dict[str, Any]]:
        """List conversation summaries for the sidebar.

        Delegated child sessions (``origin == "subagent"``) are omitted by
        default to match official DSH sidebar navigation; they remain
        accessible through their parent's Fleet / subagents views or when
        ``include_subagents=True``.

        :param limit: page size.
        :param offset: page offset.
        :param include_subagents: whether to include ``origin == "subagent"`` rows.
        :returns: wire-ready summaries, newest first as the store orders them.
        """
        if include_subagents:
            return [dump_any(summary) for summary in self.store.list(limit=limit, offset=offset)]
        all_items = self.store.list(limit=sys.maxsize, offset=0)
        visible = [summary for summary in all_items if getattr(summary, "origin", None) != "subagent"]
        return [dump_any(summary) for summary in visible[offset : offset + limit]]

    def rename_session(self, session_id: str, title: str) -> str:
        """Rename one conversation.

        :param session_id: session to rename.
        :param title: replacement title.
        :returns: the stored, normalized title.
        :raises SessionNotFoundError: when the session does not exist.
        :raises ValueError: when the title is empty after normalization.
        """
        header = self.store.set_title(session_id, title)
        cached = self._sessions.get(session_id)
        if cached is not None:
            cached.header = header
        resolved_title = header.title or ""
        self.ctx.emit(
            "sessions/changed",
            {"kind": "renamed", "sessionId": session_id, "title": resolved_title},
        )
        return resolved_title

    def registered_workspace_for_cwd(self, cwd: str | None) -> WorkspaceRecord | None:
        """Find the active workspace owning an existing external absolute directory."""
        path = self._external_directory(cwd)
        if path is None:
            return None
        matches = []
        for workspace in self.workspaces.list(include_archived=False):
            root = self._external_directory(workspace.rootPath)
            if root is not None and path.is_relative_to(root) and ".dsh-group" not in root.parts:
                matches.append((len(root.parts), workspace))
        return max(matches, key=lambda match: match[0])[1] if matches else None

    @staticmethod
    def _external_directory(cwd: str | None) -> Path | None:
        if not cwd or not Path(cwd).is_absolute():
            return None
        try:
            path = Path(cwd).resolve(strict=True)
            if AppState.is_application_directory(path) or not path.is_dir():
                return None
        except (OSError, RuntimeError, ValueError):
            return None
        return path

    @staticmethod
    def is_application_directory(path: Path) -> bool:
        """Whether a resolved directory lies inside this application's source checkout."""
        return path.is_relative_to(Path(__file__).resolve().parents[3])

    def require_workspace_cwd(self, cwd: str | None) -> str:
        """Resolve an explicit directory owned by an active user workspace."""
        path = self._external_directory(cwd)
        if path is None or self.registered_workspace_for_cwd(str(path)) is None:
            raise HarnessError("请先新建或选择一个工作区", "WORKSPACE_REQUIRED")
        return str(path)

    def create_session(
        self,
        *,
        cwd: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        reasoning_effort: str | None = None,
        title: str | None = None,
        agent_preset: str | None = None,
    ) -> Session:
        """Create a session and its agent.

        :param cwd: working directory; defaults to settings then the process cwd.
        :param model: model id; defaults to settings.
        :param provider: provider id; defaults to settings.
        :param reasoning_effort: optional reasoning effort id; defaults to settings.
        :param title: display title for the conversation list.
        :param agent_preset: optional registered agent preset id (e.g. ``standard``, ``minimal``).
        :returns: the created session.
        :raises HarnessError: with code ``MODEL_NOT_FOUND``, ``UNSUPPORTED_REASONING_EFFORT``,
            or ``PRESET_NOT_FOUND``.
        """
        call_config = self.resolve_call_config(
            provider=provider,
            model=model,
            reasoning_effort=reasoning_effort if reasoning_effort is not None else _UNSET,
        )
        workdir = cwd or self.settings.cwd or str(Path.cwd())
        header_meta: dict[str, Any] = {}
        if isinstance(agent_preset, str) and agent_preset.strip():
            resolved = self.presets.get(agent_preset.strip())
            header_meta["agentPreset"] = resolved.id
        session = self.store.create(
            cwd=workdir,
            model=call_config.model,
            selected_route=self._model_ref(call_config.provider, call_config.model, call_config.reasoningEffort),
            title=title,
            header_meta=header_meta or None,
        )
        self._sessions[session.id] = session
        self._attach_session_hooks(session)
        self._agents[session.id] = self._create_agent(session, call_config)
        self.ctx.emit("sessions/changed", {"kind": "created", "sessionId": session.id})
        return session

    def _attach_session_hooks(self, session: Session) -> None:
        self.projections.attach(session)
        if session.id not in self._bridged_sessions:
            self._bridged_sessions.add(session.id)
            if session.header.origin != "subagent":
                self.goals.attach(session)
            session.subscribe(lambda event: self.ctx.emit("session/event", {"session": session, "event": event}))

    def fork_session(
        self,
        session_id: str,
        *,
        up_to_turn: int | None = None,
        up_to_seq: int | None = None,
        origin: str | None = None,
        title: str | None = None,
    ) -> Session:
        """Fork one session at an optional turn or sequence boundary.

        :param session_id: parent session id.
        :param up_to_turn: optional inclusive turn index to branch after.
        :param up_to_seq: optional inclusive event sequence to branch after.
        :param title: optional display title for the forked session.
        :returns: the newly persisted forked session.
        """
        source = self.session(session_id)
        try:
            forked = _fork_session(
                self.store,
                source,
                up_to_turn=up_to_turn,
                up_to_seq=up_to_seq,
                origin=origin,
                title=title,
            )
        except ValueError as error:
            raise HarnessError(str(error), "INVALID_REQUEST") from error
        if up_to_turn is None and up_to_seq is None:
            goal = self.goals.get(session_id)
            if goal:
                self.goals.write(forked.id, goal)
        self._sessions[forked.id] = forked
        self._attach_session_hooks(forked)
        self.ctx.emit("sessions/changed", {"kind": "created", "sessionId": forked.id})
        return forked

    def publish_imported_session(self, imported: PreparedSessionImport, cwd: str | None) -> Session:
        """Publish validated history under a new local identity and current settings."""
        source = imported.session
        workdir = self.require_workspace_cwd(cwd) if cwd else self.settings.cwd or str(Path.cwd())
        call_config = self.resolve_call_config()
        for item in imported.new_attachments:
            self.attachments.save(item.content, item.name, item.media_type)
        session = self.store.create(
            cwd=workdir,
            model=call_config.model,
            selected_route=self._model_ref(call_config.provider, call_config.model, call_config.reasoningEffort),
            title=source.header.title,
            header_meta={"isSeeded": source.header.isSeeded},
            initial_events=source.events,
        )
        self._sessions[session.id] = session
        self._attach_session_hooks(session)
        self.ctx.emit("sessions/changed", {"kind": "created", "sessionId": session.id})
        return session

    def delete_session(self, session_id: str) -> None:
        """Delete a session and drop its live agent and background turn.

        :param session_id: session to delete.
        """
        self.session(session_id)
        task = self._tasks.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()
        for entry in list(self.ptc_workers):
            if entry.session.id == session_id:
                asyncio.get_running_loop().create_task(entry.release())
        if self.browser:
            self.browser.release(session_id)
        self._agents.pop(session_id, None)
        self._sessions.pop(session_id, None)
        for sid in self.mcp._servers:
            self.mcp.loaded.pop((sid, session_id), None)
        self._bridged_sessions.discard(session_id)
        self._pending.pop(session_id, None)
        if self.persistent_shells.has_live_shell(session_id):
            try:
                asyncio.get_running_loop().create_task(self.persistent_shells.close_session(session_id))
            except RuntimeError:
                pass
        self.store.delete(session_id)
        self.goals.sessions.pop(session_id, None)
        self.goals.clear(session_id, record=False)
        self.search_index.remove_session(session_id)
        self.ctx.emit("sessions/changed", {"kind": "deleted", "sessionId": session_id})

    def events_after(self, session_id: str, after: int) -> list[dict[str, Any]]:
        """Read the log suffix the client has not seen.

        :param session_id: session to read.
        :param after: last sequence the caller holds; ``-1`` means "everything".
        :returns: wire-ready events with ``seq > after``.
        """
        session = self.session(session_id)
        return [dump_any(event) for event in session.events if event.seq > after]

    def events_before(
        self, session_id: str, before: int, *, limit: int = 100
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read one backward history page of events strictly before ``before``.

        :param session_id: session to read.
        :param before: exclusive upper-bound sequence cursor.
        :param limit: maximum events to return in chronological order.
        :returns: ``(events, has_more)``.
        """
        session = self.session(session_id)
        eligible = [event for event in session.events if event.seq < before]
        has_more = len(eligible) > limit
        page = eligible[-limit:] if limit > 0 else []
        return [dump_any(event) for event in page], has_more

    def export_jsonl(self, session_id: str) -> str:
        """Export one session log verbatim.

        :param session_id: session to export.
        :returns: the JSONL body the store wrote.
        """
        return self.store.export_jsonl(session_id)

    # -- snapshots --------------------------------------------------------

    def snapshot(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        before_seq: int | None = None,
    ) -> dict[str, Any]:
        """Build the render-ready state of one session, with optional cursor pagination.

        :param session_id: session to project.
        :param limit: optional max tail events to include; ``None`` returns all events.
        :param before_seq: optional exclusive upper seq bound when paging backward.
        :returns: header, events, projected messages, loop position, route, pagination
            metadata, and registered session projections.
        """
        session = self.session(session_id)
        self.projections.attach(session)
        agent = self._agents.get(session_id)
        all_events = session.events
        if before_seq is not None:
            filtered = [ev for ev in all_events if ev.seq < before_seq]
        else:
            filtered = list(all_events)
        if limit is not None and limit > 0 and len(filtered) > limit:
            window = filtered[-limit:]
            has_more = True
        else:
            window = filtered
            has_more = False
        oldest_seq = window[0].seq if window else None
        return {
            "header": dump_any(session.header),
            "events": [dump_any(event) for event in window],
            "messages": [dump_any(message) for message in session.derive_messages()],
            "status": self._status(session_id, session, agent),
            "model": self._session_model(session),
            "hasMore": has_more,
            "oldestSeq": oldest_seq,
            "projections": self.projections.snapshot(session),
        }

    def _status(self, session_id: str, session: Session, agent: Any) -> dict[str, Any]:
        """Report the loop position the client switches its composer on.

        :param session_id: session in question.
        :param session: the loaded session, used when no agent reports a position.
        :param agent: its live agent, when one exists.
        :returns: ``turn``, ``step``, and ``state``.
        """
        task = self._tasks.get(session_id)
        running = task is not None and not task.done()
        frame: dict[str, Any] = {}
        reader = getattr(agent, "status_frame", None)
        if callable(reader):
            try:
                candidate = reader()
            except Exception:  # noqa: BLE001 - a status read must not break the snapshot
                candidate = None
            if isinstance(candidate, dict):
                frame = candidate
        turn = frame.get("turn")
        step = frame.get("step")
        state = frame.get("state")
        if not isinstance(state, str) or not state:
            status = getattr(agent, "status", None)
            value = getattr(status, "value", status)
            state = value if isinstance(value, str) and value else "idle"
        return {
            "turn": turn if _is_index(turn) else _last_position(session, "turn/start", "turn"),
            "step": step if _is_index(step) else _last_position(session, "step/start", "step"),
            "state": "running" if running else state,
        }

    @staticmethod
    def _model_ref(
        provider: str,
        model: str,
        reasoning_effort: str | None = None,
    ) -> dict[str, str]:
        ref: dict[str, str] = {"provider": provider, "model": model}
        if isinstance(reasoning_effort, str) and reasoning_effort:
            ref["reasoningEffort"] = reasoning_effort
        return ref

    def _session_model(self, session: Session) -> dict[str, str]:
        """Report the provider route and optional reasoning effort the session is using.

        Prefers a live or locally saved selection, then falls back to the newest logged
        ``request/header`` / ``request/context`` events, then global settings.

        :param session: session in question.
        :returns: ``provider``, ``model``, and optional ``reasoningEffort`` for this session.
        """
        agent = self._agents.get(session.id)
        reader = getattr(agent, "current_model", None)
        if callable(reader):
            active = reader()
            provider = getattr(active, "provider", None)
            model = getattr(active, "model", None)
            effort = getattr(active, "reasoningEffort", None)
            if isinstance(provider, str) and provider and isinstance(model, str) and model:
                return self._model_ref(provider, model, effort if isinstance(effort, str) else None)
        if isinstance(self.store, JsonlSessionStore):
            selected = self.store.selected_route(session.id)
            if selected:
                return dict(selected)
        header_route: tuple[str, str, str | None] | None = None
        context_route: tuple[str, str] | None = None
        for event in reversed(session.events):
            event_type = _event_type(event)
            if event_type == "plugin:session-import":
                break
            if event_type == "request/context" and context_route is None:
                provider = _event_data(event, "provider", None)
                model = _event_data(event, "model", None)
                if isinstance(provider, str) and isinstance(model, str):
                    context_route = (provider, model)
            elif event_type == "request/header" and header_route is None:
                header = _event_data(event, "header", None)
                config: Any = None
                if isinstance(header, dict):
                    config = header.get("config")
                else:
                    config = getattr(header, "config", None)
                if isinstance(config, dict):
                    provider = config.get("provider")
                    model = config.get("model")
                    effort = config.get("reasoningEffort")
                    if isinstance(provider, str) and isinstance(model, str):
                        header_route = (
                            provider,
                            model,
                            effort if isinstance(effort, str) and effort else None,
                        )
            if header_route is not None and context_route is not None:
                break
        if context_route is not None:
            c_provider, c_model = context_route
            effort = (
                header_route[2]
                if header_route is not None and header_route[0] == c_provider and header_route[1] == c_model
                else None
            )
            return self._model_ref(c_provider, c_model, effort)
        if header_route is not None:
            return self._model_ref(header_route[0], header_route[1], header_route[2])
        return self._model_ref(
            self.settings.provider,
            self.settings.model,
            self.settings.reasoningEffort,
        )

    def _effective_switch_effort(
        self,
        *,
        current: dict[str, str],
        target_provider: str,
        target_model: str | None,
        reasoning_effort: Any,
    ) -> Any:
        if reasoning_effort is not _UNSET:
            return reasoning_effort
        current_effort = current.get("reasoningEffort")
        if current_effort is None:
            return None
        same_route = (
            target_provider == current["provider"]
            and (target_model is None or target_model == current["model"])
        )
        if same_route:
            return current_effort
        # When changing models without specifying reasoningEffort, keep it only if supported.
        try:
            resolved_model_id = target_model or current["model"]
            info = self.llm.resolve_model(target_provider, resolved_model_id)
            reasoning = getattr(info, "reasoning", None)
            efforts = getattr(reasoning, "efforts", None) or ()
            if efforts and not any(getattr(e, "id", None) == current_effort for e in efforts):
                return None
        except Exception:  # noqa: BLE001 - fall back to preserving or clearing safely
            pass
        return current_effort

    def set_session_model(
        self,
        session_id: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        reasoning_effort: Any = _UNSET,
    ) -> dict[str, str]:
        """Switch one session's active provider/model/reasoningEffort without altering other sessions.

        Note: synchronous callers set the pending target route; the agent's
        ``before_request`` hook still enforces target-window compaction before
        committing ``request/header``. Interactive HTTP switches should use
        :meth:`switch_session_model` to fail fast before committing.
        """
        session = self.session(session_id)
        current = self._session_model(session)
        target_provider = provider or current["provider"]
        target_model = model or (None if provider and provider != current["provider"] else current["model"])
        effective_effort = self._effective_switch_effort(
            current=current,
            target_provider=target_provider,
            target_model=target_model,
            reasoning_effort=reasoning_effort,
        )
        call_config = self.resolve_call_config(
            provider=target_provider,
            model=target_model,
            reasoning_effort=effective_effort,
        )
        agent = self.agent_for(session_id)
        return self._commit_session_model(session_id, agent, call_config)

    async def switch_session_model(
        self,
        session_id: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        reasoning_effort: Any = _UNSET,
    ) -> dict[str, str]:
        """Switch one session's route and/or reasoning effort after verifying target-window compaction.

        1:1 parity with DSH 0.2.2-rc.5 ``compaction-basic/src/index.ts:183-203`` and
        ``api-session-controller/src/commands.ts:166-195``:
        validates ``reasoningEffort`` against the target model when declared,
        enforces target-window compaction on route changes, and records the
        normalized selection on the session's active agent.
        """
        session = self.session(session_id)
        current = self._session_model(session)
        target_provider = provider or current["provider"]
        target_model = model or (None if provider and provider != current["provider"] else current["model"])
        effective_effort = self._effective_switch_effort(
            current=current,
            target_provider=target_provider,
            target_model=target_model,
            reasoning_effort=reasoning_effort,
        )
        call_config = self.resolve_call_config(
            provider=target_provider,
            model=target_model,
            reasoning_effort=effective_effort,
        )
        agent = self.agent_for(session_id)
        previous_header = session.request_header()
        if (
            self.engine is not None
            and previous_header is not None
            and (current["provider"] != call_config.provider or current["model"] != call_config.model)
            and callable(getattr(self.engine, "compact_for_model_switch", None))
        ):
            status = getattr(getattr(agent, "status", None), "value", getattr(agent, "status", "idle"))
            if status == "idle" and callable(getattr(agent, "run_maintenance", None)):
                await agent.run_maintenance(
                    lambda sig: self.engine.compact_for_model_switch(
                        agent, call_config, sig, owner=None
                    )
                )
            else:
                await self.engine.compact_for_model_switch(
                    agent, call_config, None, owner="current-turn"
                )
        return self._commit_session_model(session_id, agent, call_config)

    def _commit_session_model(self, session_id: str, agent: Any, config: LlmCallConfig) -> dict[str, str]:
        route = self._model_ref(config.provider, config.model, config.reasoningEffort)
        if isinstance(self.store, JsonlSessionStore):
            self.store.set_model(session_id, config.model, route=route)
        elif callable(getattr(self.store, "set_model", None)):
            self.store.set_model(session_id, config.model)
        if callable(getattr(agent, "set_model", None)):
            agent.set_model(config)
        return route

    def _validate_reasoning_effort(
        self,
        provider_id: str,
        model_id: str,
        effort: str,
        *,
        strict: bool,
    ) -> str | None:
        resolve_model = getattr(self.llm, "resolve_model", None)
        if not callable(resolve_model):
            return effort
        try:
            info = resolve_model(provider_id, model_id)
        except Exception:  # noqa: BLE001 - unresolvable metadata skips effort check
            return effort
        reasoning = getattr(info, "reasoning", None)
        efforts = getattr(reasoning, "efforts", None) or ()
        if not efforts:
            return effort
        allowed = [str(getattr(item, "id", "")) for item in efforts if getattr(item, "id", None)]
        if effort in allowed:
            return effort
        if strict:
            raise HarnessError(
                f'model "{provider_id}/{model_id}" does not support reasoning effort "{effort}" '
                f"(supported: {', '.join(allowed)})",
                "UNSUPPORTED_REASONING_EFFORT",
            )
        return None

    def resolve_call_config(
        self,
        *,
        provider: str | None = None,
        model: str | None = None,
        reasoning_effort: Any = _UNSET,
    ) -> LlmCallConfig:
        """Resolve a requested route and optional reasoning effort against the registered adapters.

        :param provider: requested provider id, or ``None`` for the setting.
        :param model: requested model id, or ``None`` for the setting.
        :param reasoning_effort: explicit reasoning effort id, ``None`` to clear,
            or ``_UNSET`` to inherit from settings.
        :returns: a call config naming a registered provider, model, and effort.
        :raises HarnessError: ``MODEL_NOT_FOUND`` for an unknown provider, or
            ``UNSUPPORTED_REASONING_EFFORT`` for an unsupported effort.
        """
        provider_id = provider or self.settings.provider
        known = _provider_ids(self.llm)
        if known and provider_id not in known:
            raise HarnessError(
                f'provider "{provider_id}" is not registered; available: {", ".join(known)}',
                "MODEL_NOT_FOUND",
            )
        rows = [row for row in _model_rows(self.llm) if row.get("provider") == provider_id]
        model_id = model or self.settings.model
        if rows and not any(row.get("id") == model_id for row in rows):
            model_id = str(rows[0].get("id") or model_id)
        config = self.settings.call_config()
        config.provider = provider_id
        config.model = model_id
        if reasoning_effort is _UNSET:
            effort = config.reasoningEffort
            explicit = False
        elif reasoning_effort is None:
            effort = None
            explicit = True
        elif isinstance(reasoning_effort, str):
            stripped = reasoning_effort.strip()
            effort = stripped if stripped else None
            explicit = True
        else:
            raise HarnessError(
                f"reasoningEffort must be a string, got {reasoning_effort!r}",
                "UNSUPPORTED_REASONING_EFFORT",
            )
        if effort is not None:
            effort = self._validate_reasoning_effort(
                provider_id,
                model_id,
                effort,
                strict=explicit,
            )
        config.reasoningEffort = effort
        return config

    # -- agents -----------------------------------------------------------

    def agent_for(self, session_id: str) -> Any:
        """Return the live agent for a session, creating it on first use.

        :param session_id: session in question.
        :returns: the agent driving that session.
        """
        existing = self._agents.get(session_id)
        if existing is not None:
            return existing
        session = self.session(session_id)
        looped = self._loop_agent(session_id)
        if looped is not None:
            self._agents[session_id] = looped
            return looped
        if isinstance(self.loop, AgentLoop):
            repair_open_turn(session)
        agent = self._create_agent(session, self._session_call_config(session))
        self._agents[session_id] = agent
        return agent

    def _loop_agent(self, session_id: str) -> Any:
        """Ask the loop whether it already holds a cached agent for this session.

        :param session_id: session in question.
        :returns: the loop's already-cached agent, or ``None`` when it has none.
        """
        if isinstance(self.loop, AgentLoop):
            return self.loop._agents.get(session_id)
        lookup = getattr(self.loop, "agent_for", None)
        if not callable(lookup):
            return None
        try:
            return lookup(session_id)
        except Exception:  # noqa: BLE001 - the loop's miss signal is not part of the contract
            return None

    def _build_preset_tool_scope(self, session: Session) -> tuple[ToolRegistry, ToolPipeline] | None:
        """Select the tool registry and execution pipeline for a scoped preset."""
        preset = self._session_preset(session)
        if preset is None:
            return None
        workdir = session.header.cwd or self.settings.cwd or str(Path.cwd())
        if preset.id == "ptc":
            from dsh.tools.ptc import ProgramRegistry

            registry = ProgramRegistry(self, session)
            return registry, ToolPipeline(registry, cwd=workdir, policy_gate=self._enforce_tool_policy,
                                          spill_store=self.spill)
        if not preset.persistentShell:
            registry = self.plugins.plane(preset.id).registry
            return registry, ToolPipeline(registry, cwd=workdir, policy_gate=self._enforce_tool_policy,
                                          spill_store=self.spill)
        scoped_registry = ToolRegistry()
        persistent_tool = PersistentShellTool(self.persistent_shells)
        scoped_registry.register(persistent_tool)
        if preset.allowedTools is not None:
            for name in preset.allowedTools:
                if name == persistent_tool.name:
                    continue
                existing = self.registry.resolve(name)
                if existing is not None:
                    scoped_registry.register(existing)
        scoped_pipeline = ToolPipeline(
            scoped_registry,
            cwd=workdir,
            policy_gate=self._enforce_tool_policy,
            spill_store=self.spill,
        )
        return scoped_registry, scoped_pipeline

    def _create_agent(
        self,
        session: Session,
        call_config: LlmCallConfig,
        *,
        prompt: SystemPromptAssembler | None = None,
    ) -> Any:
        """Create one agent through the loop factory.

        :param session: session to drive.
        :param call_config: route and sampling knobs for its requests.
        :param prompt: optional scoped system-prompt assembler override.
        :returns: the created agent.
        """
        factory = self.loop.create_agent
        effective_prompt = prompt
        if self.uses_windows_standard_context(session):
            child_sections = (
                section for section in (prompt.sections if prompt is not None else ())
                if section.name in ("subagent:delegation", "subagent:role")
            )
            effective_prompt = self._build_session_prompt_assembler(session, child_sections)
        if effective_prompt is None and (
            self._session_preset(session) is not None or self._is_employee_directory(session)
        ):
            effective_prompt = self._build_session_prompt_assembler(session)
        scoped_tools = self._build_preset_tool_scope(session)
        kwargs: dict[str, Any] = {"model": call_config}
        if effective_prompt is not None:
            kwargs["prompt"] = effective_prompt
        if scoped_tools is not None:
            kwargs["tools"], kwargs["pipeline"] = scoped_tools
        try:
            agent = factory(session, **kwargs)
        except TypeError:
            agent = None
        if agent is None and effective_prompt is not None:
            try:
                agent = factory(session, model=call_config, prompt=effective_prompt)
            except TypeError:
                agent = None
        if agent is None:
            try:
                agent = factory(session, model=call_config)
            except TypeError:
                agent = factory(session)
        context = self._windows_standard_context
        if context is not None and self.uses_windows_standard_context(session):
            def prepare_context(turn: int, step: int, claimed: Any, first_attempt: bool) -> list[Any]:
                policy = render_policy_context(
                    self.permissions.get_preset(session.id, session=session),
                    session.header.cwd,
                    self.permissions.get_additional_writable_roots(session.id),
                )
                parent_agent = self._agents.get(session.header.parentSession or "")
                return context.messages(
                    session,
                    turn,
                    step,
                    claimed,
                    policy=policy,
                    approval_policy=self.permissions.get_approval_policy(session.id, session=session),
                    parent=parent_agent.session if parent_agent is not None else None,
                    tool_names={schema.name for schema in agent._effective_schemas()},
                    first_attempt=first_attempt,
                    goal=self.goals.context(session.id),
                )

            agent.request_context_provider = prepare_context
        if hasattr(agent, "prepare_references"):
            from dsh.context.session_reference import prepare
            agent.prepare_references = lambda claimed: prepare(self, session, claimed)
        preset = self._session_preset(session)
        if (not self._is_employee_directory(session) and (preset is None or preset.includeAgentInstructions)
                and hasattr(agent, "request_context_provider")):
            from dsh.context.instruction_context import InstructionContext

            instructions = InstructionContext(session, self.home)
            session.instruction_context = instructions
            runtime = agent.request_context_provider

            def with_instructions(turn, step, claimed, first_attempt):
                context_rows = instructions.messages()
                if runtime:
                    context_rows.extend(runtime(turn, step, claimed, first_attempt))
                return context_rows

            agent.request_context_provider = with_instructions
        wake_binder = getattr(agent, "set_wake_callback", None)
        if callable(wake_binder):
            wake_binder(lambda sid=session.id, ag=agent: self.start_turn(sid, ag))
        return agent

    # -- real subagent runtime (1:1 packages/subagent/child-agent.ts) -----

    def _attach_subagent_runtime(self) -> None:
        """Bind ``self.subagents`` to real persisted child sessions and AgentLoop runs."""

        def _depth_resolver(parent_session_id: str) -> int:
            try:
                parent = self.session(parent_session_id)
            except Exception:  # noqa: BLE001 - parent may not be persisted in synthetic tests
                return 0
            depth = getattr(parent.header, "delegationDepth", None)
            return int(depth) if isinstance(depth, int) and not isinstance(depth, bool) else 0

        def _prepare_child_session(record: SubagentRecord) -> str:
            parent: Session | None = None
            try:
                parent = self.session(record.parentSession)
            except Exception:  # noqa: BLE001 - allow delegation even if parent is transient
                parent = None

            if parent is not None:
                call_config = self._session_call_config(parent)
                workdir = parent.header.cwd or self.settings.cwd or str(Path.cwd())
                # 0.2.2-rc.5: fork inherits parent's preset; spawn accepts explicit preset or parent's.
                resolved_preset = (
                    parent.header.agentPreset
                    if record.mode == "fork"
                    else (record.preset or parent.header.agentPreset)
                )
            else:
                call_config = self.resolve_call_config()
                workdir = self.settings.cwd or str(Path.cwd())
                resolved_preset = record.preset

            # Apply built-in subagent model selection policy (1:1 tool-subagent):
            # explicit call route (when allowModelChoice is on) > configured defaultModel > parent model.
            call_config = self._resolve_subagent_call_config(record, call_config)

            # 0.2.2-rc.5 subagent-fork-in-process: capture parent's completed-turn prefix ONCE at creation.
            seed_events: list[Any] = []
            if record.mode == "fork" and parent is not None:
                seed_events = completed_turn_prefix(parent.events)

            header_meta: dict[str, Any] = {
                "parentSession": record.parentSession,
                "isSeeded": len(seed_events) > 0,
                "origin": "subagent",
                "delegationDepth": record.delegationDepth,
            }
            if resolved_preset:
                header_meta["agentPreset"] = resolved_preset

            first_line = (record.prompt.strip().splitlines() or ["子智能体任务"])[0].strip()
            short_prompt = first_line if len(first_line) <= 60 else f"{first_line[:59]}…"
            title = f"[{record.role}] {short_prompt}"

            if seed_events and parent is not None:
                seed = Session(parent.header, seed_events)
                seed.append("session/end-seed", EndSeedData(inherited=True), time=seed_events[-1].time)
                seed_events = seed.events
            child = self.store.create(
                cwd=workdir,
                model=call_config.model,
                selected_route=self._model_ref(call_config.provider, call_config.model, call_config.reasoningEffort),
                title=title,
                header_meta=header_meta,
                initial_events=seed_events,
            )
            self._sessions[child.id] = child
            self.projections.attach(child)

            # Inherit parent sandbox mode and pin approvalPolicy: 'never' (child-agent.ts).
            try:
                parent_perm = self.permissions.get_state(record.parentSession).get("preset")
                if isinstance(parent_perm, str) and parent_perm:
                    self.permissions.set_preset(child.id, parent_perm, session=child, source="delegation")
                self.permissions.set_approval_policy(child.id, "never", session=child, source="delegation")
            except Exception:  # noqa: BLE001 - best-effort permission inheritance
                pass

            # Build scoped child SystemPromptAssembler with official delegation context + role/preset.
            extra_sections = list(getattr(self.prompt, "sections", ()) or ())
            extra_sections.append(
                PromptSection("subagent:delegation", 150, SUBAGENT_DELEGATION_CONTEXT)
            )
            extra_sections.append(
                PromptSection(
                    "subagent:role",
                    160,
                    f"Delegated subagent role: {record.role}. Complete the delegated task thoroughly "
                    "and return a clear, structured final answer to the delegating agent.",
                )
            )
            if resolved_preset:
                try:
                    preset_obj = self.presets.get(resolved_preset)
                    if preset_obj is not None and preset_obj.systemPrompt.strip():
                        extra_sections.append(
                            PromptSection("subagent:preset", 170, preset_obj.systemPrompt.strip())
                        )
                except Exception:  # noqa: BLE001 - unknown preset falls back cleanly
                    pass

            child_prompt = SystemPromptAssembler(
                cwd=workdir,
                sections=extra_sections,
                include_environment=getattr(self.prompt, "include_environment", True),
                include_agent_instructions=getattr(self.prompt, "include_agent_instructions", False),
            )

            child_agent = self._create_agent(child, call_config, prompt=child_prompt)
            self._agents[child.id] = child_agent

            record.sessionId = child.id
            record.provider = call_config.provider
            record.model = call_config.model
            self.ctx.emit(
                "sessions/changed",
                {
                    "kind": "subagent-created",
                    "sessionId": child.id,
                    "parentSession": record.parentSession,
                },
            )
            return child.id

        async def _run_child_turn(record: SubagentRecord, prompt_text: str | None) -> str:
            child_id = record.sessionId or record.id
            child_session = self.session(child_id)
            child_agent = self.agent_for(child_id)
            start_event_index = len(child_session.events)

            # Direct human input already lives in the durable Agent inbox.
            if prompt_text is not None:
                msg = create_user_message(
                    [TextBlock(text=prompt_text)],
                    source={
                        "kind": "agent-message",
                        "form": "relay",
                        "senderSessionId": record.parentSession,
                        "role": record.role,
                    },
                )
                child_agent.enqueue(msg)
            await child_agent.run()

            # Collect durable metrics over child-owned events (excluding inherited seed).
            own_events = child_owned_events(child_session.events)
            turn_events = child_session.events[start_event_index:]
            turn_count = 0
            step_count = 0
            in_tok = 0
            out_tok = 0
            cache_tok = 0
            total_tok = 0
            last_end_kind: str | None = None
            last_error_msg: str | None = None

            for ev in own_events:
                ev_type = _event_type(ev)
                if ev_type == "turn/start":
                    turn_count += 1
                elif ev_type == "step/start":
                    step_count += 1
                elif ev_type == "assistant/message":
                    usage = _event_data(ev, "usage", None)
                    if usage is not None:
                        u_dict = dump_any(usage) if not isinstance(usage, dict) else usage
                        it = int(u_dict.get("inputTokens") or 0)
                        ot = int(u_dict.get("outputTokens") or 0)
                        ct = int(u_dict.get("cacheReadTokens") or 0)
                        tt = int(u_dict.get("totalTokens") or (it + ot + ct))
                        in_tok += it
                        out_tok += ot
                        cache_tok += ct
                        total_tok += tt

            for ev in turn_events:
                if _event_type(ev) == "turn/end":
                    reason = _event_data(ev, "reason", None)
                    r_dict = dump_any(reason) if reason is not None and not isinstance(reason, dict) else (reason or {})
                    if isinstance(r_dict, dict):
                        last_end_kind = str(r_dict.get("kind") or "")
                        err_obj = r_dict.get("error")
                        if isinstance(err_obj, dict):
                            last_error_msg = str(err_obj.get("message") or err_obj.get("code") or "subagent turn failed")

            record.turnCount = turn_count
            record.stepCount = step_count
            record.inputTokens = in_tok
            record.outputTokens = out_tok
            record.cacheReadTokens = cache_tok
            record.totalTokens = total_tok

            if last_end_kind == "aborted":
                raise asyncio.CancelledError("subagent turn aborted")
            if last_end_kind in ("error", "blocked"):
                raise HarnessError(last_error_msg or "subagent turn failed", "SUBAGENT_ERROR")

            # 0.2.2-rc.5 subagent/src/assistant-output.ts: select ONLY the last non-empty assistant message.
            return final_assistant_text(turn_events) or "(subagent completed without text output)"

        def _notify_parent_settled(record: SubagentRecord) -> None:
            """Deliver a ``subagent-settled`` notice into the parent's ``next-step`` inbox (#21)."""
            root = self.root_session_id(record.parentSession)
            if root in self.goals.armed and not self.subagents.running_for_root(root):
                self.start_turn(root)
            # The workflow returns a single aggregate result to its caller.
            if (record.sessionId or record.id) in self.workflow_members:
                return
            parent_agent = self._agents.get(record.parentSession)
            if parent_agent is None or getattr(parent_agent, "inbox", None) is None:
                return
            summary = (record.result or record.error or f"subagent {record.status}").strip()
            short_summary = summary if len(summary) <= 120 else f"{summary[:119]}…"
            notice = create_user_message(
                [TextBlock(text=f"Subagent [{record.role}] ({record.sessionId or record.id}) {record.status}: {summary}")],
                source={
                    "kind": "subagent-settled",
                    "form": "notice",
                    "summary": short_summary,
                    "senderSessionId": record.sessionId or record.id,
                    "stopReason": record.status,
                },
            )
            enqueue_step = getattr(parent_agent, "enqueue_step", None)
            if callable(enqueue_step):
                enqueue_step(notice)
            else:
                parent_agent.inbox.append("next-step", notice)

        def _cancel_child(record: SubagentRecord) -> None:
            child_id = record.sessionId or record.id
            try:
                self.interrupt(child_id)
            except Exception:  # noqa: BLE001 - best-effort cancel
                pass

        self.subagents.configure_runtime(
            runner=_run_child_turn,
            session_preparer=_prepare_child_session,
            canceller=_cancel_child,
            depth_resolver=_depth_resolver,
            restorer=self._restore_child_record,
            on_settled=_notify_parent_settled,
        )

    def _restore_child_record(self, parent_session_id: str, child_id: str) -> SubagentRecord | None:
        """Cold-restore a persisted child subagent session for continuation after restart (#19)."""
        try:
            child = self.session(child_id)
        except Exception:  # noqa: BLE001 - missing/unreadable session cannot be restored
            return None
        if getattr(child.header, "origin", None) != "subagent":
            return None
        child_parent = getattr(child.header, "parentSession", None)
        if child_parent != parent_session_id and self.root_session_id(child.id) != self.root_session_id(parent_session_id):
            return None

        title = child.header.title or ""
        role = "subagent"
        if title.startswith("[") and "]" in title:
            role = title[1 : title.index("]")].strip() or "subagent"

        own_events = child_owned_events(child.events)
        turn_count = 0
        step_count = 0
        in_tok = 0
        out_tok = 0
        cache_tok = 0
        total_tok = 0
        status = "completed"
        ended_at: int | None = None
        first_prompt = ""
        for ev in own_events:
            ev_type = _event_type(ev)
            if ev_type == "user/message" and not first_prompt:
                data = getattr(ev, "data", None)
                content = getattr(data, "content", None)
                if content:
                    first_prompt = extract_text_content(list(content)).strip()
            elif ev_type == "turn/start":
                # Only live drivers can still be running after a restart.
                status = "stopped"
                ended_at = None
                turn_count += 1
            elif ev_type == "step/start":
                step_count += 1
            elif ev_type == "assistant/message":
                usage = _event_data(ev, "usage", None)
                if usage is not None:
                    u_dict = dump_any(usage) if not isinstance(usage, dict) else usage
                    it = int(u_dict.get("inputTokens") or 0)
                    ot = int(u_dict.get("outputTokens") or 0)
                    ct = int(u_dict.get("cacheReadTokens") or 0)
                    tt = int(u_dict.get("totalTokens") or (it + ot + ct))
                    in_tok += it
                    out_tok += ot
                    cache_tok += ct
                    total_tok += tt
            elif ev_type == "turn/end":
                reason = _event_data(ev, "reason", None)
                r_dict = dump_any(reason) if reason is not None and not isinstance(reason, dict) else (reason or {})
                kind = str(r_dict.get("kind") or "completed") if isinstance(r_dict, dict) else "completed"
                if kind in ("aborted", "interrupted"):
                    status = "stopped"
                elif kind in ("error", "blocked"):
                    status = "failed"
                else:
                    status = "completed"
                ev_time = getattr(ev, "time", None)
                if isinstance(ev_time, int):
                    ended_at = ev_time

        route = self._session_model(child)
        mode = "fork" if getattr(child.header, "isSeeded", False) else "spawn"
        return SubagentRecord(
            id=child.id,
            sessionId=child.id,
            parentSession=child_parent or parent_session_id,
            role=role,
            mode=mode,  # type: ignore[arg-type]
            prompt=first_prompt or title,
            preset=child.header.agentPreset,
            provider=route.get("provider"),
            model=route.get("model"),
            delegationDepth=child.header.delegationDepth or 1,
            status=status,  # type: ignore[arg-type]
            result=final_assistant_text(own_events),
            turnCount=turn_count,
            stepCount=step_count,
            totalTokens=total_tok,
            inputTokens=in_tok,
            outputTokens=out_tok,
            cacheReadTokens=cache_tok,
            startedAt=child.header.createdAt,
            endedAt=ended_at,
        )

    def agent_roster(self, sid: str) -> list[dict[str, Any]]:
        root = self.root_session_id(sid)
        task = self._tasks.get(root)
        roster = [{"sessionId": root, "name": "lead", "parentSession": None,
                   "description": "root agent", "status": "running" if task and not task.done() else "inactive"}]
        seen = {root}
        by_parent: dict[str, list[str]] = {}
        for summary in self.store.list(limit=sys.maxsize):
            if summary.origin == "subagent" and summary.parentSession:
                by_parent.setdefault(summary.parentSession, []).append(summary.id)
        for parent in roster:
            pid = parent["sessionId"]
            live = {r.sessionId or r.id: r for r in self.subagents.list(pid)}
            for child in dict.fromkeys([*by_parent.get(pid, []), *live]):
                if child in seen:
                    continue
                seen.add(child)
                row = live.get(child) or self._restore_child_record(pid, child)
                if row:
                    prefix = "" if pid == root else parent["name"] + "/"
                    roster.append({"sessionId": child, "name": prefix + row.role,
                                   "parentSession": pid, "description": row.role,
                                   "status": "running" if row.status == "running" else "inactive"})
        # A duplicate role is not an address. Fall back to the durable id.
        names: set[str] = set()
        duplicates = set()
        for item in roster:
            if item["name"] in names:
                duplicates.add(item["name"])
            names.add(item["name"])
        for item in roster[1:]:
            if item["name"] in duplicates:
                item["name"] = item["sessionId"]
        return roster

    def resolve_member(self, sid: str, name: str) -> str:
        if name == sid:
            return sid
        matches = [a["sessionId"] for a in self.agent_roster(sid) if name in (a["name"], a["sessionId"])]
        if len(matches) != 1:
            raise HarnessError("成员不存在或重名，请用 list_agents 核对会话 ID", "INVALID_REQUEST")
        return matches[0]

    def list_subagents(self, parent_session_id: str) -> list[dict[str, Any]]:
        """List live + persisted child subagent records for ``parent_session_id``."""
        by_id: dict[str, dict[str, Any]] = {}
        for rec in self.subagents.list(parent_session_id):
            d = rec.to_dict()
            by_id[str(d.get("sessionId") or d.get("id"))] = d

        # Hydrate persisted `origin == "subagent"` child sessions from disk across restarts.
        for summary in self.store.list(limit=sys.maxsize, offset=0):
            if getattr(summary, "origin", None) != "subagent":
                continue
            if getattr(summary, "parentSession", None) != parent_session_id:
                continue
            if summary.id in by_id:
                continue
            restored = self._restore_child_record(parent_session_id, summary.id)
            if restored is not None:
                by_id[summary.id] = {**restored.to_dict(), "title": summary.title}

        items = list(by_id.values())
        items.sort(key=lambda item: int(item.get("startedAt") or 0))
        return items

    def _session_call_config(self, session: Session) -> LlmCallConfig:
        """Resolve the call config for an already-stored session.

        :param session: session to drive.
        :returns: the route and reasoning effort the session last used, else settings.
        """
        config = self.settings.call_config()
        route = self._session_model(session)
        if route.get("provider") and route.get("model"):
            config.provider = route["provider"]
            config.model = route["model"]
            config.reasoningEffort = route.get("reasoningEffort")
        return config

    def enqueue(self, session_id: str, message: Any, *, mode: str = "next-turn") -> int:
        """Queue one user message and make sure a turn is running.

        :param session_id: target session.
        :param message: the user message to append on the model-visible surface.
        :param mode: ``"next-turn"`` queues a new turn; ``"next-step"`` steers a running turn.
        :returns: the one-based turn index the message will run in.
        """
        header = self.session(session_id).header
        if header.origin == "subagent" and header.parentSession:
            self.subagents.check_resume(header.parentSession, session_id)
        agent = self.agent_for(session_id)
        if mode == "next-step" and callable(getattr(agent, "enqueue_step", None)):
            agent.enqueue_step(message)
        else:
            agent.enqueue(message)
        if header.origin == "subagent" and header.parentSession:
            self.subagents.wake_for_user(header.parentSession, session_id)
            return self.next_turn(session_id)
        self._pending[session_id] = True
        self.start_turn(session_id, agent)
        return self.next_turn(session_id)

    def recover_scheduled_inboxes(self) -> None:
        """Wake persisted scheduled deliveries while leaving manual input parked."""
        for summary in self.store.list(limit=sys.maxsize):
            try:
                header, events, _ = self.store.read_cold_log(summary.id)
                if header.origin == "subagent":
                    continue
                queues, claims = replay_inbox(events)
                if any(message.source.kind == "schedule"
                       for message in (*queues["next-turn"], *queues["next-step"], *claims)):
                    self.start_turn(summary.id)
            except Exception:  # noqa: BLE001 - one unreadable session must not prevent startup
                logger.warning("could not recover scheduled inbox for %s", summary.id, exc_info=True)

    def next_turn(self, session_id: str) -> int:
        """Predict the turn index the next queued prompt will run in.

        Turn numbers are one-based in both ports: the agent opens ``turn/start``
        with ``current + 1``.

        :param session_id: session in question.
        :returns: the index the next turn will be assigned.
        """
        agent = self._agents.get(session_id)
        reader = getattr(agent, "status_frame", None)
        if callable(reader):
            try:
                frame = reader()
            except Exception:  # noqa: BLE001 - a status read must not block a prompt
                frame = None
            if isinstance(frame, dict) and _is_index(frame.get("turn")):
                return int(frame["turn"]) + 1
        return _last_position(self.session(session_id), "turn/start", "turn") + 1

    def start_turn(self, session_id: str, agent: Any | None = None) -> None:
        """Drive ``agent.run()`` in the background, at most once per session.

        If ``agent`` is currently in ``maintenance`` (e.g. manual compaction),
        latches the wake request on the agent instead of launching a concurrent turn
        so the queued input runs only after maintenance exits (0.2.2-rc.5 parity).

        :param session_id: session in question.
        :param agent: the agent to run; resolved when omitted.
        """
        live = agent if agent is not None else self.agent_for(session_id)
        request_wake = getattr(live, "request_wake", None)
        if callable(request_wake) and not request_wake():
            return
        task = self._tasks.get(session_id)
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.error("cannot start a turn for %s: no running event loop", session_id)
            return
        self._tasks[session_id] = loop.create_task(
            self._drive(session_id, live), name=f"dsh-turn-{session_id}"
        )

    def _job_notice(self, record: Any, tail: str) -> None:
        sid = record.sessionId
        agent = self._agents.get(sid)
        if not agent:
            return
        summary = f"Job {record.id} {record.status}"
        message = create_user_message([TextBlock(text=f"{summary}\n{tail}")],
                                      source={"kind": "tool-jobs", "form": "notice", "summary": summary})
        if agent.status_frame()["state"] == "cancelled":
            agent.enqueue_step(message)
        else:
            self.enqueue(sid, message, mode="next-step" if agent.status_frame()["state"] == "running" else "next-turn")

    def arm_goal(self, sid: str) -> None:
        """Continuation permission belongs to this process, never to a restored log."""
        if self._is_subagent_session(sid):
            raise HarnessError("请在主会话推进目标", "INVALID_REQUEST")
        if self.goals.get(sid) is None:
            return
        self.goals.armed.add(sid)
        self.start_turn(sid)

    def cancel_goal(self, sid: str) -> None:
        self.goals.armed.discard(sid)
        if sid in self.goals.attempts:
            self.interrupt(sid)

    async def _goal_round(self, sid: str, agent: Any) -> bool:
        if sid not in self.goals.armed:
            return False
        goal = self.goals.get(sid)
        if not goal or goal.status != "active":
            self.goals.armed.discard(sid)
            return False
        if agent.inbox.next_turn:
            # Cold manual queues are parked until a human actually sends.
            self.goals.armed.discard(sid)
            return False
        if self.subagents.running_for_root(sid):
            return False  # Last descendant settlement wakes the driver.
        if goal.rounds >= goal.maxRounds:
            self.goals.set(sid, goal.objective, criteria=goal.criteria, status="blocked", blocker="round-limit")
            return False
        session = self.session(sid)
        start = len(session.events)
        attempt = (goal.id, goal.revision)
        self.goals.attempts[sid] = attempt
        message = create_user_message(
            [TextBlock(text=f"Goal round {goal.rounds + 1}/{goal.maxRounds}. Advance this objective: "
                            f"{goal.objective}. When achieved, call update_goal with action complete, "
                            f"goal_id {goal.id}, revision {goal.revision}. If blocked report a stable reason. "
                            "Never change the goal. Respect all tool permissions.")],
            source={"kind": "goal", "goalId": goal.id, "revision": goal.revision, "round": goal.rounds + 1},
        )
        try:
            agent.enqueue(message)
            await agent.run()
        finally:
            self.goals.attempts.pop(sid, None)
            agent.inbox.remove(message.id)
        events = session.events[start:]
        admitted = any(e.type == "user/message" and e.data.id == message.id for e in events)
        end = next((e.data.reason.kind for e in events if e.type == "turn/end"), None)
        if not admitted or end != "completed":
            latest = self.goals.get(sid)
            if not latest or attempt == (latest.id, latest.revision):
                self.goals.armed.discard(sid)
        await asyncio.sleep(0)
        return sid in self.goals.armed or bool(self._pending.get(sid))

    async def _drive(self, session_id: str, agent: Any) -> None:
        """Run turns until the inbox stays empty.

        ``run()`` settles one turn; a message enqueued mid-turn is picked up by
        looping on the ``_pending`` flag instead of starting a second concurrent
        ``run()`` on the same agent.

        :param session_id: session being driven.
        :param agent: the agent to run.
        """
        self.ctx.emit("agent/status", {"sessionId": session_id, "agent": agent, "status": "running"})
        try:
            while True:
                self._pending.pop(session_id, None)
                # A settlement notice is context for the next turn, never an
                # independent paid request before an automatic round.
                if session_id in self.goals.armed and not agent.inbox.can_claim("next-turn"):
                    if not await self._goal_round(session_id, agent):
                        break
                    continue
                await agent.run()
                await self._maybe_generate_llm_title(session_id)
                if not self._pending.get(session_id) and session_id not in self.goals.armed:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a failed turn is logged, the transport stays up
            self.goals.armed.discard(session_id)
            logger.exception("agent run failed for session %s", session_id)
            self._pending.pop(session_id, None)
        finally:
            self.ctx.emit("agent/status", {"sessionId": session_id, "agent": agent, "status": "idle"})

    async def _maybe_generate_llm_title(self, session_id: str) -> None:
        """Upgrade a fallback title via LLM when ``titleProvider == 'llm'``."""
        if self.settings.titleProvider != TITLE_PROVIDER_LLM:
            return
        try:
            session = self.session(session_id)
        except HarnessError:
            return
        if session.header.titleSource in ("user", TITLE_PROVIDER_LLM):
            return
        try:
            generated = await self.generate_title(session_id)
        except Exception:  # noqa: BLE001 - title generation never fails a turn
            logger.debug("async LLM title generation failed for %s", session_id, exc_info=True)
            return
        if generated:
            self.persist_title(session_id, generated)

    def interrupt(self, session_id: str) -> None:
        """Cancel the live turn of one session.

        :param session_id: session to interrupt.
        """
        agent = self.agent_for(session_id)
        if self.browser:
            self.browser.release(session_id)
        self.goals.armed.discard(session_id)
        if session_id in self.goals.attempts:
            goal = self.goals.get(session_id)
            if goal and goal.status == "active":
                self.goals.set(session_id, goal.objective, criteria=goal.criteria, status="paused")
        cancel = getattr(agent, "cancel", None)
        if callable(cancel):
            self._pending.pop(session_id, None)
            cancel(keep_inbox=True)

    async def wait_idle(self, session_id: str, timeout: float | None = 60.0) -> None:
        """Await the background turn until the session settles.

        :param session_id: session to await.
        :param timeout: seconds to wait, or ``None`` to wait indefinitely.
        :raises TimeoutError: when the turn is still running at the deadline.
        """
        session = self._sessions.get(session_id)
        if session and session.header.origin == "subagent" and session.header.parentSession:
            await self.subagents.wait_agent(session.header.parentSession, session_id, timeout_seconds=timeout)
            return
        task = self._tasks.get(session_id)
        if task is not None and not task.done():
            await asyncio.wait_for(asyncio.shield(task), timeout)
            return
        agent = self._agents.get(session_id)
        when_idle = getattr(agent, "when_idle", None)
        if callable(when_idle):
            await asyncio.wait_for(when_idle(), timeout)

    def close(self) -> None:
        """Cancel every background turn and dispose the runtime context."""
        self.mcp.close()
        if self.browser:
            self.browser.close()
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
        self._tasks.clear()
        for entry in list(self.ptc_workers):
            if entry.proc and entry.proc.returncode is None:
                entry.proc.kill()
        plugins = getattr(self, "plugins", None)
        if plugins is not None:
            plugins.dispose_all()
        self.multi_providers.dispose()
        self.ctx.dispose()
        self.search_index.close()
        if isinstance(self.store, JsonlSessionStore):
            self.store.close()

    async def close_async(self) -> None:
        """Asynchronously close persistent terminals, jobs, subagents, schedules, then finish teardown."""
        try:
            await self.schedules.stop_all()
            turns = [task for task in self._tasks.values() if not task.done()]
            for task in turns:
                task.cancel()
            if turns:
                await asyncio.gather(*turns, return_exceptions=True)
            await self.mcp.close_all()
            if self.browser:
                await self.browser.close_all()
            await self.jobs.close_all()
            await asyncio.gather(*(entry.release() for entry in self.ptc_workers))
            await self.subagents.close_all()
            await self.terminals.close_all()
            await self.persistent_shells.close_all()
        finally:
            self.close()

    # -- provider profiles & credentials ----------------------------------

    def _profiles_path(self) -> Path:
        return self.home / "providers.json"

    def list_provider_profiles(self) -> list[dict[str, Any]]:
        """Return safe summaries of all user-defined multi-provider profiles."""
        return self.multi_providers.list_profiles()

    def update_provider_profiles(self, profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Validate, persist, and hot-reload user-defined provider profiles."""
        if self.settings.provider in self.multi_providers.registered_ids and not any(
            item.get("id") == self.settings.provider for item in profiles
        ):
            raise HarnessError("请先切换默认提供商，再删除当前提供商。", "INVALID_PROVIDER_PROFILE")
        # Strip inline raw apiKey before writing providers.json (prefer apiKeyRef).
        sanitized: list[dict[str, Any]] = []
        for item in profiles:
            entry = dict(item)
            entry.pop("apiKey", None)
            entry.pop("api_key", None)
            sanitized.append(entry)

        def persist() -> None:
            atomic_write_text(self._profiles_path(), json.dumps(sanitized, indent=2, ensure_ascii=False) + "\n")

        self.multi_providers.reload(profiles, persist=persist)
        summary = self.multi_providers.list_profiles()
        self.ctx.emit("settings/updated", self.settings_view())
        return summary

    def list_credentials(self) -> list[dict[str, Any]]:
        """List stored and known credential keys with masked previews."""
        extra_refs = ["DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"]
        for profile in self.multi_providers.list_profiles():
            ref = profile.get("apiKeyRef")
            if isinstance(ref, str) and ref and ref not in extra_refs:
                extra_refs.append(ref)
        return [
            {
                "ref": item.ref,
                "configured": item.configured,
                "source": item.source,
                "writable": item.writable,
                "masked": item.masked,
            }
            for item in self.credentials.list_keys(extra_refs=extra_refs)
        ]

    def set_credential(self, ref: str, value: str) -> dict[str, Any]:
        """Store one credential and refresh managed adapters."""
        self.credentials.set(ref, value)
        self.multi_providers.refresh_credentials()
        if ref == "DEEPSEEK_API_KEY":
            self.apply_settings()
        info = self.credentials.describe(ref)
        return {
            "ref": ref,
            "configured": info.configured,
            "source": info.source,
            "writable": info.writable,
            "masked": info.masked,
        }

    def delete_credential(self, ref: str) -> bool:
        """Delete one credential from the managed store and refresh adapters."""
        removed = self.credentials.delete(ref)
        self.multi_providers.refresh_credentials()
        if ref == "DEEPSEEK_API_KEY":
            self.apply_settings()
        return removed

    def deepseek_key(self) -> str | None:
        """Keep referenced secrets out of the serialized settings."""
        return self.settings.apiKey or self.credentials.get("DEEPSEEK_API_KEY")

    # -- compaction, usage, and titles ------------------------------------

    @property
    def compaction_ready(self) -> bool:
        """Whether a compaction engine and its meter are assembled.

        :returns: ``True`` when the compaction endpoints may run real work.
        """
        return self.engine is not None and self.meter is not None

    def attach_compaction(self) -> None:
        """Give the agent loop the seam its three hook points call.

        Called once at assembly and again after a settings change, so a replaced
        engine reaches every agent the loop drives.
        """
        seam = LoopCompaction(
            self.engine,
            auto_enabled=self.builtin_config.agentLoop.autoCompact,
        )
        self.compaction = seam
        setter = getattr(self.loop, "set_compaction", None)
        if callable(setter):
            setter(seam)

    async def flush_session(self, session: Session) -> None:
        """Force one session log to disk after a compaction transaction commits.

        The JSONL store flushes every appended event, so this is a no-op for the
        shipped provider; a future buffered provider implements ``flush`` here.

        :param session: session whose log must be durable.
        """
        flusher = getattr(self.store, "flush", None)
        if not callable(flusher):
            return
        try:
            result = flusher(session)
        except TypeError:
            result = flusher(session.id)
        if inspect.isawaitable(result):
            await result

    async def compact_now(self, session_id: str) -> dict[str, Any]:
        """Run one manual compaction transaction over the selected span.

        :param session_id: session to compact.
        :returns: the wire payload describing the committed transaction.
        :raises HarnessError: ``unavailable`` before assembly, ``not_found`` for an
            unknown session, ``busy`` while a turn is open, ``empty`` when nothing
            is compactable.
        """
        self.session(session_id)
        engine = self.engine
        if engine is None:
            raise HarnessError(COMPACTION_UNAVAILABLE_MESSAGE, "unavailable")
        agent = self.agent_for(session_id)
        result = await engine.compact_now(agent, None)
        if result is None:
            raise HarnessError("nothing to compact in this session", "empty")
        return compaction_payload(result)

    def context_report(self, session_id: str) -> dict[str, Any]:
        """Report the token pressure of one session.

        The engine owns the measurement, the capacity fallback, and the compaction
        budgets, so the transport only forwards its report. Optional fields it
        cannot determine are omitted rather than reported as zero, which lets the
        client draw a bar without a percentage instead of a wrong one.

        :param session_id: session to measure.
        :returns: the wire payload described by ``GET /context``.
        :raises HarnessError: ``unavailable`` before the engine is assembled.
        """
        session = self.session(session_id)
        engine = self.engine
        if engine is None:
            raise HarnessError(COMPACTION_UNAVAILABLE_MESSAGE, "unavailable")
        report = engine.context_report(session)
        if not isinstance(report, dict):
            raise HarnessError("compaction engine returned no context report", "commit")
        payload = dict(report)
        for optional in ("pressureTokens", "contextWindow", "thresholdTokens", "retainTokens"):
            if payload.get(optional) is None:
                payload.pop(optional, None)
        return payload

    def usage_report(self, session_id: str) -> dict[str, Any]:
        """Report per-turn token usage and compaction savings of one session.

        :param session_id: session to summarise.
        :returns: the wire payload described by ``GET /usage``.
        :raises HarnessError: ``unavailable`` before the meter is assembled.
        """
        session = self.session(session_id)
        if self.meter is None:
            raise HarnessError(COMPACTION_UNAVAILABLE_MESSAGE, "unavailable")
        session_usage, turn_usage = _usage_functions()
        totals = session_usage(session)
        turns = turn_usage(session)
        return {
            "totals": {
                "inputTokens": getattr(totals, "input_tokens", 0),
                "cacheReadTokens": getattr(totals, "cache_read_tokens", 0),
                "cacheWriteTokens": getattr(totals, "cache_write_tokens", 0),
                "outputTokens": getattr(totals, "output_tokens", 0),
                "totalTokens": getattr(totals, "total_tokens", 0),
                "costUsd": getattr(totals, "cost_usd", None),
            },
            "turns": [
                {
                    "turn": getattr(turn, "turn", 0),
                    "requests": getattr(turn, "requests", 0),
                    "inputTokens": getattr(turn, "input_tokens", 0),
                    "cacheReadTokens": getattr(turn, "cache_read_tokens", 0),
                    "cacheWriteTokens": getattr(turn, "cache_write_tokens", 0),
                    "outputTokens": getattr(turn, "output_tokens", 0),
                    "totalTokens": getattr(turn, "total_tokens", 0),
                    "costUsd": getattr(turn, "cost_usd", None),
                }
                for turn in turns
            ],
            "compaction": {
                "count": getattr(totals, "compaction_count", 0),
                "shadowedTokens": getattr(totals, "compaction_shadowed_tokens", 0),
                "summaryTokens": getattr(totals, "compaction_summary_tokens", 0),
                "savedTokens": getattr(totals, "compaction_saved_tokens", 0),
            },
        }

    def title_provider_for(self) -> Any | None:
        """Build the model title provider for the configured route.

        :returns: a provider when ``titleProvider`` is ``llm`` and a route exists,
            else ``None`` so callers keep the deterministic fallback.
        """
        if self.settings.titleProvider != TITLE_PROVIDER_LLM:
            return None
        config = self.settings.call_config()
        return _construct(
            LlmTitleProvider,
            self.llm,
            provider=config.provider,
            model=config.model,
        )

    async def generate_title(self, session_id: str) -> str | None:
        """Name one session from its first human message.

        The model path is used only when ``titleProvider`` selects it; any failure
        falls back to the deterministic first-prompt title, so naming never blocks
        a request.

        :param session_id: session to name.
        :returns: the title to display, or ``None`` when the session has no human text.
        """
        session = self.session(session_id)
        text = _first_user_text(session)
        if not text.strip():
            return None
        provider = self.title_provider_for()
        if provider is not None:
            title = await provider.generate(session, text)
            if title:
                return title
        return fallback_session_title(text) or None

    def persist_title(self, session_id: str, title: str) -> bool:
        """Store one generated title when the store can record its provenance.

        The store distinguishes only a user rename from the automatic fallback, so
        a model title is persisted only where the store accepts an explicit source;
        otherwise the caller keeps the deterministic title already stored.

        :param session_id: session to rename.
        :param title: generated title.
        :returns: ``True`` when the title was written.
        """
        setter = getattr(self.store, "set_title", None)
        if not callable(setter):
            return False
        parameters = {}
        try:
            parameters = inspect.signature(setter).parameters
        except (TypeError, ValueError):
            parameters = {}
        if "source" not in parameters:
            logger.info(
                "store records only user renames; keeping the deterministic title for %s",
                session_id,
            )
            return False
        try:
            header = setter(session_id, title, source=TITLE_PROVIDER_LLM)
        except (HarnessError, ValueError) as error:
            logger.warning("could not persist generated title for %s: %s", session_id, error)
            return False
        resolved_title = getattr(header, "title", None) or title
        self.ctx.emit(
            "sessions/changed",
            {"kind": "renamed", "sessionId": session_id, "title": resolved_title},
        )
        return True

    # -- settings ---------------------------------------------------------

    def settings_view(self) -> dict[str, Any]:
        """Render settings for the wire with the credential masked.

        :returns: camelCase settings fields, including the effective title
            provider and the resolved compaction policy when one is assembled.
        """
        return {
            "provider": self.settings.provider,
            "model": self.settings.model,
            "reasoningEffort": self.settings.reasoningEffort,
            "apiKey": mask_secret(self.deepseek_key()),
            "temperature": self.settings.temperature,
            "maxTokens": self.settings.maxTokens,
            "cwd": self.settings.cwd,
            "titleProvider": self.settings.titleProvider,
            "contextLimitTokens": self.settings.contextLimitTokens,
            "compaction": self.compaction_config(),
        }

    def compaction_config(self) -> dict[str, Any] | None:
        """Report the resolved compaction policy the engine is enforcing.

        :returns: the resolved policy, or ``None`` while no engine is assembled.
        """
        engine = self.engine
        if engine is None:
            return None
        resolved = getattr(engine, "config", None)
        if resolved is None:
            return None
        dumper = getattr(resolved, "__dataclass_fields__", None)
        if dumper is not None and dataclasses.is_dataclass(resolved):
            return dump_any(resolved)
        return resolved if isinstance(resolved, dict) else dump_any(resolved)

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Apply a partial settings update and persist it.

        A masked ``apiKey`` echoed back by the client means "unchanged"; an empty
        string or explicit ``null`` clears the credential.

        :param patch: fields present in the request body.
        :returns: the updated masked settings view.
        :raises HarnessError: with code ``INVALID_REQUEST`` for an unknown title provider.
        """
        candidate = dataclasses.replace(self.settings)
        for name in ("provider", "model", "cwd"):
            value = patch.get(name)
            if isinstance(value, str) and value:
                setattr(candidate, name, value)
        if "provider" in patch or "model" in patch:
            route = self.resolve_call_config(provider=candidate.provider, model=candidate.model)
            candidate.model = route.model
            candidate.reasoningEffort = route.reasoningEffort
        if "reasoningEffort" in patch:
            raw_effort = patch.get("reasoningEffort")
            if raw_effort is None or (isinstance(raw_effort, str) and raw_effort.strip() == ""):
                candidate.reasoningEffort = None
            elif isinstance(raw_effort, str):
                validated = self._validate_reasoning_effort(
                    candidate.provider,
                    candidate.model,
                    raw_effort.strip(),
                    strict=True,
                )
                candidate.reasoningEffort = validated
            else:
                raise HarnessError(
                    f"reasoningEffort must be a string, got {raw_effort!r}",
                    "UNSUPPORTED_REASONING_EFFORT",
                )
        if "temperature" in patch:
            temperature = patch.get("temperature")
            candidate.temperature = (
                float(temperature) if isinstance(temperature, (int, float))
                and not isinstance(temperature, bool) else None
            )
        if "maxTokens" in patch:
            max_tokens = patch.get("maxTokens")
            candidate.maxTokens = (
                int(max_tokens) if isinstance(max_tokens, int)
                and not isinstance(max_tokens, bool) else None
            )
        title_provider = patch.get("titleProvider", _UNSET)
        if title_provider is not _UNSET and title_provider is not None:
            if title_provider not in TITLE_PROVIDERS:
                raise HarnessError(
                    f"titleProvider must be one of {', '.join(TITLE_PROVIDERS)}",
                    "INVALID_REQUEST",
                )
            candidate.titleProvider = title_provider
        limit = patch.get("contextLimitTokens", _UNSET)
        if limit is not _UNSET and limit is not None:
            if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
                raise HarnessError(
                    "contextLimitTokens must be a positive integer",
                    "INVALID_REQUEST",
                )
            candidate.contextLimitTokens = limit
        api_key = patch.get("apiKey", _UNSET)
        if api_key is not _UNSET:
            if not isinstance(api_key, str) or api_key == "":
                candidate.apiKey = None
            elif not is_masked_secret(api_key):
                candidate.apiKey = api_key
        save_settings(self.home, candidate)
        self.settings = candidate
        self.apply_settings()
        view = self.settings_view()
        self.ctx.emit("settings/updated", view)
        return view

    def apply_settings(self) -> None:
        """Push mutable settings into the running capabilities.

        Working-directory changes reach the tool pipeline's default cwd, context
        ceiling changes reach the compaction engine, and API key updates (including
        clearing a manual override) reach the DeepSeek adapter immediately.
        """
        cwd = self.settings.cwd
        if cwd:
            setter = getattr(self.pipeline, "set_cwd", None)
            if callable(setter):
                setter(cwd)
            elif hasattr(self.pipeline, "cwd"):
                setattr(self.pipeline, "cwd", cwd)
        engine = self.engine
        if engine is not None:
            # The engine reads this on every pressure decision, so a new ceiling
            # applies to the next step without rebuilding the capability.
            engine.context_limit_tokens = self.settings.contextLimitTokens
        self.adapters["deepseek"].set_api_key(self.deepseek_key())

    def _parse_model_route(
        self,
        spec: str,
        *,
        explicit_provider: str | None = None,
        fallback_provider: str,
    ) -> tuple[str, str]:
        """Split ``provider/model`` or ``model`` against registered model rows."""
        raw = spec.strip()
        if explicit_provider and explicit_provider.strip():
            return explicit_provider.strip(), raw
        if "/" in raw:
            left, right = raw.split("/", 1)
            if left.strip() and right.strip():
                return left.strip(), right.strip()
        for row in _model_rows(self.llm):
            if row.get("id") == raw and isinstance(row.get("provider"), str) and row["provider"]:
                return str(row["provider"]), raw
        return fallback_provider, raw

    def _resolve_subagent_call_config(
        self,
        record: SubagentRecord,
        inherited: LlmCallConfig,
    ) -> LlmCallConfig:
        """Resolve effective LLM route for a new delegated subagent."""
        sub_cfg = self.builtin_config.subagent
        chosen_spec: str | None = None
        chosen_provider: str | None = None
        if sub_cfg.allowModelChoice and record.requestedModel:
            chosen_spec = record.requestedModel
            chosen_provider = record.requestedProvider
        elif sub_cfg.defaultModel and sub_cfg.defaultModel != "inherit":
            chosen_spec = sub_cfg.defaultModel
        if not chosen_spec:
            return inherited
        provider_id, model_id = self._parse_model_route(
            chosen_spec,
            explicit_provider=chosen_provider,
            fallback_provider=inherited.provider,
        )
        # Match upstream tool-subagent: an explicit subagent route clears inherited reasoningEffort.
        return LlmCallConfig(
            provider=provider_id,
            model=model_id,
            reasoningEffort=None,
            temperature=inherited.temperature,
            maxTokens=inherited.maxTokens,
        )

    def builtin_config_view(self) -> dict[str, Any]:
        """Return live built-in plugin settings, defaults, and available web providers."""
        return {
            "config": self.builtin_config.to_json(),
            "defaults": BuiltinPluginConfig.defaults_json(),
            "webProviders": web_provider_catalog(),
        }

    def update_builtin_config_patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Validate, persist, and hot-apply a partial built-in plugin config update."""
        self.builtin_config = merge_builtin_config(self.builtin_config, patch)
        save_builtin_config(self.home, self.builtin_config)
        self.apply_builtin_config()
        view = self.builtin_config_view()
        self.ctx.emit("plugins/builtin-config-updated", view)
        return view

    def apply_builtin_config(self) -> None:
        """Push built-in plugin configuration into live subagent, web, loop, and shell runtimes."""
        cfg = self.builtin_config

        # 1. Subagent limits and model choice policy
        self.subagents.max_depth = cfg.subagent.maxDepth
        self.subagents.max_parallel = cfg.subagent.maxParallel
        self.subagents.allow_model_choice = cfg.subagent.allowModelChoice

        # 2. Web search & fetch providers, result limit, and timeout
        search_tool = self.registry.resolve("web_search")
        if search_tool is not None and callable(getattr(search_tool, "configure", None)):
            search_enabled = cfg.webSearch.searchProvider != "disabled"
            search_tool.configure(
                max_results=cfg.webSearch.searchMaxResults,
                enabled=search_enabled,
            )

        fetch_tool = self.registry.resolve("web_fetch")
        if fetch_tool is not None and callable(getattr(fetch_tool, "configure", None)):
            fetch_mode = cfg.webSearch.fetchProvider
            fetch_timeout_ms = cfg.webSearch.fetchTimeoutMs
            if fetch_mode == "deepseek-fetch-api":
                provider = make_deepseek_fetch_provider(
                    self.deepseek_key,
                    get_timeout_s=lambda: self.builtin_config.webSearch.fetchTimeoutMs / 1000.0,
                )
                fetch_tool.configure(provider=provider, timeout_ms=fetch_timeout_ms, enabled=True)
            elif fetch_mode == "disabled":
                fetch_tool.configure(timeout_ms=fetch_timeout_ms, enabled=False)
            else:
                async def _configured_http_fetch(url: str) -> str:
                    return await http_fetch_provider(
                        url,
                        timeout_s=self.builtin_config.webSearch.fetchTimeoutMs / 1000.0,
                    )

                fetch_tool.configure(provider=_configured_http_fetch, timeout_ms=fetch_timeout_ms, enabled=True)

        # 3. Agent loop concurrency, step limit, and automatic compaction toggle
        loop_cfg = getattr(self.loop, "config", None)
        if loop_cfg is not None:
            loop_cfg.max_parallel_tools = cfg.agentLoop.maxParallelTools
            loop_cfg.max_steps = cfg.agentLoop.maxSteps
        for agent in self._agents.values():
            agent_cfg = getattr(agent, "_config", None)
            if agent_cfg is not None:
                agent_cfg.max_parallel_tools = cfg.agentLoop.maxParallelTools
                agent_cfg.max_steps = cfg.agentLoop.maxSteps
        if self.compaction is not None:
            self.compaction.auto_enabled = cfg.agentLoop.autoCompact

        # 4. Terminal / shell command timeout and per-stream byte output ceiling
        standard_tools = self.windows_standard_tools
        for tool in (
            self.registry.resolve("bash"),
            standard_tools.resolve("pwsh") if standard_tools is not None else None,
        ):
            if tool is not None and callable(getattr(tool, "configure", None)):
                tool.configure(
                    default_timeout_ms=cfg.terminal.timeoutMs,
                    max_output_bytes=cfg.terminal.maxOutputBytes,
                )


def _is_index(value: Any) -> bool:
    """Recognize a boolean-free integer turn or step index.

    :param value: candidate index.
    :returns: ``True`` when the value is an ``int`` that is not a ``bool``.
    """
    return isinstance(value, int) and not isinstance(value, bool)


def compaction_payload(result: Any) -> dict[str, Any]:
    """Project one compaction result into its wire payload.

    :param result: ``CompactionResult`` produced by the engine.
    :returns: the camelCase object ``POST /compact`` returns.
    """
    shadowed_range = getattr(result, "shadowed_range", None) or {}
    if not isinstance(shadowed_range, dict):
        shadowed_range = {}
    return {
        "compactionId": getattr(result, "compaction_id", ""),
        "startSeq": getattr(result, "start_seq", 0),
        "summarySeq": getattr(result, "summary_seq", 0),
        "endSeq": getattr(result, "end_seq", 0),
        "summary": dump_any(getattr(result, "summary", [])),
        "shadowedRange": {
            "start": shadowed_range.get("start", 0),
            "end": shadowed_range.get("end", 0),
        },
        "shadowedSeqs": list(getattr(result, "shadowed_seqs", ()) or ()),
        "shadowedTokenCount": getattr(result, "shadowed_token_count", 0),
    }


def _first_user_text(session: Session) -> str:
    """Read the first human message text from a session.

    :param session: session to inspect.
    :returns: the text, or ``""`` when the log holds no human message.
    """
    for event in session.events:
        if _event_type(event) != "user/message":
            continue
        data = event.data if not isinstance(event, dict) else event.get("data")
        source = getattr(data, "source", None)
        if getattr(source, "kind", None) != "user":
            continue
        content = getattr(data, "content", None) or []
        return extract_text_content(content, separator=" ", trim=True)
    return ""


def _usage_functions() -> tuple[Callable[[Session], Any], Callable[[Session], Any]]:
    """Load the token-meter usage projections.

    :returns: ``(session_usage, turn_usage)``.
    :raises HarnessError: with code ``unavailable`` when the meter is not installed.
    """
    try:
        module = importlib.import_module("dsh.llm.token_meter.usage")
    except ImportError as error:
        raise HarnessError(COMPACTION_UNAVAILABLE_MESSAGE, "unavailable") from error
    return module.session_usage, module.turn_usage


def _last_position(session: Session, event_type: str, field_name: str) -> int:
    """Read the newest turn or step index from the log.

    :param session: session to scan.
    :param event_type: ``turn/start`` or ``step/start``.
    :param field_name: payload field holding the index.
    :returns: the newest index, or ``0`` when the log holds none.
    """
    position = 0
    for event in session.events:
        if _event_type(event) != event_type:
            continue
        value = _event_data(event, field_name, None)
        if isinstance(value, int) and not isinstance(value, bool):
            position = value
    return position


def _load_provider_profiles(path: Path, manager: MultiProviderManager) -> None:
    if not path.is_file():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        logger.warning("ignoring unreadable %s: %s", path, error)
        return
    if isinstance(raw, list):
        try:
            manager.reload(raw)
        except Exception as error:  # noqa: BLE001 - bad user profile must not crash startup
            logger.warning("failed loading provider profiles: %s", error)


def build_state(home: Path | None = None) -> AppState:
    """Assemble the full capability graph the transport serves.

    :param home: process data directory; defaults to :func:`default_home`.
    :returns: the assembled application state.
    """
    root = Path(home) if home is not None else default_home()
    root.mkdir(parents=True, exist_ok=True)
    settings = load_settings(root)

    credentials = CredentialStore(root, cwd=settings.cwd)
    api_key = settings.apiKey or credentials.get("DEEPSEEK_API_KEY")
    base_url = os.environ.get("DEEPSEEK_BASE_URL")

    store = JsonlSessionStore(root / SESSIONS_DIRNAME)
    llm = LlmRuntime()
    warnings: list[str] = []

    deepseek = _construct(DeepSeekAdapter, api_key=api_key, base_url=base_url)
    llm.register(deepseek)
    mock = _construct(MockAdapter)
    llm.register(mock)

    attachments = AttachmentStore(root)

    def _resolve_attachment_image(ref: Any) -> str | None:
        attachment_id = getattr(ref, "attachmentId", None)
        if not isinstance(attachment_id, str) or not attachment_id:
            return None
        try:
            return attachments.to_data_url(attachment_id)
        except Exception:  # noqa: BLE001 - missing/corrupted attachment falls back to handle text
            return None

    if callable(getattr(deepseek, "set_image_resolver", None)):
        deepseek.set_image_resolver(_resolve_attachment_image)
    multi_providers = MultiProviderManager(llm, credentials, image_resolver=_resolve_attachment_image)
    _load_provider_profiles(root / "providers.json", multi_providers)
    providers = _provider_ids(llm)
    if settings.provider not in providers:
        settings.provider = "deepseek"
    if settings.provider == "deepseek" and not api_key and "mock" in providers:
        settings.provider = "mock"
    rows = [row for row in _model_rows(llm) if row.get("provider") == settings.provider]
    if rows and not any(row.get("id") == settings.model for row in rows):
        settings.model = str(rows[0].get("id") or settings.model)

    registry = ToolRegistry()
    search_provider = make_deepseek_search_provider(lambda: deepseek.api_key)
    for tool in discover_tools(warnings):
        if tool.name == "web_search":
            registry.register(WebSearchTool(provider=search_provider))
        elif tool.name == "web_fetch":
            registry.register(WebFetchTool(provider=http_fetch_provider))
        else:
            registry.register(tool)
    if registry.resolve("apply_patch") is None:
        registry.register(ApplyPatchTool())
    if registry.resolve("read_image") is None:
        registry.register(ReadImageTool())

    cwd = settings.cwd or str(Path.cwd())
    settings.cwd = cwd
    spill_store = SpillStore(root / "spills")
    repeat_guard = RepeatToolReminder()
    pipeline = _construct(ToolPipeline, registry, cwd=cwd, spill_store=spill_store)
    prompt = _construct(
        SystemPromptAssembler,
        cwd=cwd,
        tools=registry,
        registry=registry,
        provider=settings.provider,
        model=settings.model,
        include_agent_instructions=False,
    )
    config = LoopConfig(model=settings.call_config())
    loop = AgentLoop(
        store=store,
        llm=llm,
        tools=registry,
        pipeline=pipeline,
        prompt=prompt,
        config=config,
        repeat_guard=repeat_guard,
    )

    state = AppState(
        home=root,
        settings=settings,
        attachments=attachments,
        credentials=credentials,
        multi_providers=multi_providers,
        store=store,
        llm=llm,
        registry=registry,
        pipeline=pipeline,
        prompt=prompt,
        loop=loop,
        config=config,
    )
    state.spill = spill_store
    state.repeat_guard = repeat_guard
    state.ctx.provide("spill", spill_store)
    state.ctx.provide("repeatGuard", repeat_guard)

    # Register Phase 4 & Phase 7 interactive and orchestration tools against state managers.
    for extra_tool in (
        AskUserQuestionTool(state.ask_user),
        EnterPlanModeTool(state.plan_manager),
        ExitPlanModeTool(state.plan_manager),
        JobListTool(state.jobs),
        JobOutputTool(state.jobs),
        JobStopTool(state.jobs),
        JobKillTool(state.jobs),
        WorkflowTool(state),
        PresentTool(),
        ListAgentsTool(state),
        RelayTool(state),
        InterruptAgentTool(state),
        TeamTaskGetTool(state.team),
        InvokeSubagentTool(state.subagents),
        WaitAgentTool(state.subagents, agent_resolver=state.agent_for),
        SendAgentMessageTool(state.subagents),
        StopAgentTool(state.subagents),
        TeamTaskCreateTool(state.team),
        TeamTaskUpdateTool(state.team),
        TeamTaskListTool(state.team),
        GetGoalTool(state.goals),
        CreateGoalTool(state.goals),
        UpdateGoalTool(state.goals),
        ScheduleTaskTool(state.schedules),
        SkillTool(state.skills),
        LoadSkillTool(state.skills),
        *build_session_query_tools(state.session_query),
    ):
        if registry.resolve(extra_tool.name) is None:
            registry.register(extra_tool)

    if sys.platform == "win32" and os.environ.get("DSH_WINDOWS_APPS"):
        try:
            from dsh.tools.desktop import DesktopTool
            desktop = DesktopTool(state, os.environ["DSH_WINDOWS_APPS"].split(";"),
                                  controls=os.environ.get("DSH_WINDOWS_CONTROL_APPS", "").split(";"),
                                  system_apps=os.environ.get("DSH_WINDOWS_SYSTEM_INPUT_APPS", "").split(";"))
            registry.register(desktop)
            state.desktop = desktop
        except (ValueError, OSError) as error:
            warnings.append(f"desktop: {error}")

    try:
        state.mcp.sync_tools_into(registry)
    except Exception as error:  # noqa: BLE001 - bad MCP cache must not crash server startup
        warnings.append(f"mcp: {error}")

    if os.environ.get("DSH_BROWSER_ORIGINS"):
        try:
            from dsh.tools.browser import BrowserProvider
            browser = BrowserProvider(state, os.environ["DSH_BROWSER_ORIGINS"])
            browser.install()
            state.browser = browser
            state.mcp.sync_resources()
        except Exception as error:
            warnings.append(f"browser-use: {error}")

    state.adapters = {
        getattr(adapter, "provider", getattr(adapter, "name", "adapter")): adapter
        for adapter in (deepseek, mock)
    }

    state.meter, state.engine, state.pruner = _assemble_compaction(
        llm,
        warnings,
        flush=state.flush_session,
        context_limit_tokens=settings.contextLimitTokens,
    )
    from dsh.plugins.context_insights import apply_context_prompt_sections
    from dsh.plugins.loader import PluginRegistry

    state.plugins = PluginRegistry(root, state=state)
    for tools in (state.registry, state.windows_standard_tools):
        if tools:
            skill = tools.resolve("skill")
            if isinstance(skill, SkillTool):
                skill.plugin_lookup = state.plugins.load_skill
    apply_context_prompt_sections(state)
    state.attach_compaction()
    state.apply_builtin_config()
    state.warnings = warnings
    for warning in warnings:
        logger.warning("tool registration: %s", warning)
    return state


def _assemble_compaction(
    llm: LlmRuntime,
    warnings: list[str],
    *,
    flush: Callable[[Session], Any] | None = None,
    context_limit_tokens: int | None = None,
) -> tuple[Any | None, Any | None, Any | None]:
    """Assemble the token meter, compaction engine, and result pruner.

    The capabilities are imported lazily so the transport stays runnable while a
    build has no compaction package installed; the compaction endpoints then
    report ``unavailable`` instead of failing at import time.

    :param llm: the assembled LLM runtime the engine calls for summaries.
    :param warnings: sink for assembly failures reported to the operator.
    :param flush: durability callback a manual compaction awaits before returning.
    :param context_limit_tokens: operator ceiling on the budgeted window; a model
        advertising more is run at this smaller capacity.
    :returns: ``(meter, engine, pruner)``, all ``None`` when unavailable.
    """
    try:
        meter_module = importlib.import_module("dsh.llm.token_meter.meter")
        engine_module = importlib.import_module("dsh.compaction.engine")
        pruner_module = importlib.import_module("dsh.compaction.tool_result_pruner")
    except ImportError as error:
        logger.info("compaction engine is not assembled: %s", error)
        warnings.append(f"compaction: {error}")
        return None, None, None
    try:
        meter = _construct(meter_module.TokenMeter)
        pruner = _construct(pruner_module.ToolResultPruner, meter=meter)
        engine = _construct(
            engine_module.BasicCompactionEngine,
            meter=meter,
            runtime=llm,
            resolve_model_info=getattr(llm, "resolve_model", None),
            pruner=pruner,
            flush=flush,
            context_limit_tokens=context_limit_tokens,
        )
    except Exception as error:  # noqa: BLE001 - a broken capability must not sink the server
        logger.warning("compaction assembly failed: %s", error)
        warnings.append(f"compaction: {error}")
        return None, None, None
    return meter, engine, pruner


__all__ = [
    "AppState",
    "COMPACTION_UNAVAILABLE_MESSAGE",
    "SETTINGS_FILENAME",
    "SESSIONS_DIRNAME",
    "Settings",
    "TITLE_PROVIDERS",
    "TITLE_PROVIDER_FALLBACK",
    "TITLE_PROVIDER_LLM",
    "build_state",
    "compaction_payload",
    "default_home",
    "discover_tools",
    "dump_any",
    "is_masked_secret",
    "load_settings",
    "mask_secret",
    "save_settings",
]
