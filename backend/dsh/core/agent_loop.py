"""Agent factory: one driver per session, created on demand.

Port of the factory half of ``packages/core/agent-loop/src/index.ts`` without
the cordis machinery: the loop owns the session store and the shared services,
creates an :class:`~dsh.core.agent.Agent` for a session, and hands the same
agent back for repeat lookups so concurrent readers observe one driver.

Example:
    >>> loop = AgentLoop(store=store, llm=llm, tools=registry,  # doctest: +SKIP
    ...                  pipeline=pipeline, prompt=assembler, config=LoopConfig())
    >>> agent = loop.create_agent(store.create(cwd=None, model="deepseek-chat"))  # doctest: +SKIP

Deviation:
    * No plugin lifecycle, configured-agent startup, resume path, session
      preparation, persistence write handles, or disposer ownership. The HTTP
      layer decides when to load a session and when to rewrite its log; the loop
      only binds services to an agent.
    * :meth:`AgentLoop.agent_for` repairs an interrupted tail turn before binding
      the driver, matching ``resume`` in the TypeScript source. ``create_agent``
      never repairs: a caller that binds an already-loaded session directly owns
      that decision.
    * ``AgentLoop`` does not own the asyncio task that runs an agent; callers
      ``await agent.run()`` (or schedule it) themselves.
    * Compaction is a seam, not loop-internal logic: the driver calls
      :meth:`LoopCompaction.before_step` before ``step/start`` and
      :meth:`LoopCompaction.recover_overflow` when a request is rejected with
      ``CONTEXT_WINDOW_EXCEEDED``. The TypeScript source binds the same three
      points inside its turn driver; this port keeps them in one small object
      attached to every agent so the loop module stays a factory.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Callable

from dsh.core.agent import Agent, AgentStatus, LoopConfig, expand_stream
from dsh.core.repair import repair_open_turn
from dsh.core.session import Session, SessionStore

if TYPE_CHECKING:  # pragma: no cover - typing only, the modules own the runtime
    from dsh.llm.runtime import LlmRuntime
    from dsh.tools.pipeline import ToolPipeline
    from dsh.tools.registry import ToolRegistry

    from dsh.contracts.llm import LlmCallConfig
    from dsh.core.system_prompt import SystemPromptAssembler

__all__ = [
    "Agent",
    "AgentLoop",
    "AgentStatus",
    "CONTEXT_OVERFLOW_CODE",
    "LoopCompaction",
    "LoopConfig",
    "expand_stream",
]

CONTEXT_OVERFLOW_CODE = "CONTEXT_WINDOW_EXCEEDED"
"""Provider failure code that means the request exceeded the context window."""

logger = logging.getLogger("dsh.core.agent_loop")


class LoopCompaction:
    """The compaction seam the turn driver calls at its three hook points.

    :param engine: a ``BasicCompactionEngine``-shaped object, or ``None`` while the
        capability is not assembled (every hook then does nothing).
    :param max_overflow_retries: override for the engine's own
        ``maxOverflowRetries``; ``None`` reads the resolved policy.
    """

    def __init__(
        self,
        engine: Any | None = None,
        *,
        max_overflow_retries: int | None = None,
        auto_enabled: bool = True,
    ) -> None:
        self.engine = engine
        self._max_overflow_retries = max_overflow_retries
        self.auto_enabled: bool = auto_enabled
        self._warned_targets: set[str] = set()
        self._overflow_attempts: dict[str, int] = {}
        self.results: list[Any] = []

    # -- configuration ----------------------------------------------------

    @property
    def enabled(self) -> bool:
        """Whether a compaction engine is attached.

        :returns: ``True`` when the hooks can run.
        """
        return self.engine is not None

    def set_engine(self, engine: Any | None) -> None:
        """Replace the engine after a settings change.

        :param engine: the new engine, or ``None`` to disable the hooks.
        """
        self.engine = engine

    @property
    def max_overflow_retries(self) -> int:
        """Bound on retries after a context-window rejection.

        :returns: the resolved retry budget, defaulting to ``1``.
        """
        if self._max_overflow_retries is not None:
            return max(0, int(self._max_overflow_retries))
        resolved = getattr(self.engine, "config", None)
        value = getattr(resolved, "maxOverflowRetries", None)
        if isinstance(value, int) and not isinstance(value, bool):
            return max(0, value)
        return 1

    # -- hook 1: pre-step pressure ---------------------------------------

    async def before_step(self, agent: Agent, signal: Any = None) -> Any | None:
        """Compact before ``step/start`` when the request exceeds the threshold.

        A failure never interrupts the turn: the driver proceeds with the context
        it has, exactly as a session without compaction would.

        :param agent: the agent about to open a step.
        :param signal: caller cancellation event.
        :returns: the compaction result, or ``None`` when nothing was compacted.
        """
        if self.engine is None or not self.auto_enabled:
            return None
        try:
            result = await self.engine.compact_if_needed(agent, "pressure", signal)
        except Exception as error:  # noqa: BLE001 - compaction is best-effort in-turn
            self._warn_once(agent, error)
            return None
        if result is not None:
            self.results.append(result)
        return result

    async def before_request(self, agent: Agent, target_config: Any, signal: Any = None) -> Any | None:
        """Enforce target-model window compaction before committing a model switch.

        Matches 0.2.2-rc.5 ``ctx.on('agent/request')`` in ``compaction-basic/src/index.ts``.
        """
        if self.engine is None:
            return None
        switcher = getattr(self.engine, "compact_for_model_switch", None)
        if not callable(switcher):
            return None
        result = await switcher(agent, target_config, signal, owner="current-turn")
        if result is not None:
            self.results.append(result)
        return result

    def _warn_once(self, agent: Agent, error: BaseException) -> None:
        """Report one compaction failure, collapsing repeated target misconfigurations.

        ``TargetPressureConfigError`` names the route whose capacity is unknown;
        the same route fails on every step, so it is reported once per target.

        :param agent: agent whose step failed to compact.
        :param error: the raised failure.
        """
        session_id = getattr(agent, "session_id", getattr(getattr(agent, "session", None), "id", "?"))
        target_key = getattr(error, "target_key", None)
        if isinstance(target_key, str) and target_key:
            if target_key in self._warned_targets:
                logger.debug("compaction unavailable for target %s (already reported)", target_key)
                return
            self._warned_targets.add(target_key)
            logger.warning(
                "compaction skipped for target %s in session %s: %s", target_key, session_id, error
            )
            return
        logger.warning("compaction failed for session %s: %s", session_id, error)

    # -- hook 2: context-window recovery ----------------------------------

    def overflow_attempts(self, agent: Agent) -> int:
        """Read how many overflow retries this turn already consumed.

        :param agent: agent in question.
        :returns: the attempt count for the current turn.
        """
        return self._overflow_attempts.get(self._key(agent), 0)

    def note_success(self, agent: Agent) -> None:
        """Clear retry bookkeeping after a step committed an assistant message.

        :param agent: agent whose step succeeded.
        """
        self._overflow_attempts.pop(self._key(agent), None)

    def note_idle(self, agent: Agent) -> None:
        """Clear retry bookkeeping when the agent turned idle.

        :param agent: agent that finished its run.
        """
        self._overflow_attempts.pop(self._key(agent), None)

    async def recover_overflow(self, agent: Agent, signal: Any = None) -> bool:
        """Compact and let the driver retry a rejected step.

        The retry is granted only when the surface generation actually advanced,
        so a compaction that changed nothing cannot loop the driver forever.

        :param agent: the agent whose request was rejected.
        :param signal: caller cancellation event.
        :returns: ``True`` when the caller should retry the step.
        """
        if self.engine is None or not self.auto_enabled:
            return False
        key = self._key(agent)
        attempts = self._overflow_attempts.get(key, 0)
        if attempts >= self.max_overflow_retries:
            logger.warning(
                "context overflow in session %s: retry budget of %d exhausted",
                key,
                self.max_overflow_retries,
            )
            return False
        generation = _replace_generation(agent)
        try:
            result = await self.engine.compact_if_needed(agent, "context-overflow", signal)
        except Exception as error:  # noqa: BLE001 - a failed recovery is reported, not raised
            self._warn_once(agent, error)
            return False
        if result is None:
            return False
        if _replace_generation(agent) <= generation:
            logger.warning(
                "context overflow in session %s: compaction changed nothing; not retrying", key
            )
            return False
        self._overflow_attempts[key] = attempts + 1
        self.results.append(result)
        logger.info(
            "context overflow in session %s: compacted %d tokens, retrying step %d/%d",
            key,
            getattr(result, "shadowed_token_count", 0),
            attempts + 1,
            self.max_overflow_retries,
        )
        return True

    @staticmethod
    def _key(agent: Agent) -> str:
        """Read one agent's session identity for bookkeeping.

        :param agent: agent in question.
        :returns: the session id, or ``"?"`` when the agent carries none.
        """
        return str(getattr(agent, "session_id", getattr(getattr(agent, "session", None), "id", "?")))


def _replace_generation(agent: Agent) -> int:
    """Read the surface replace generation that proves a compaction committed.

    :param agent: agent in question.
    :returns: the generation counter, or ``0`` when the session exposes none.
    """
    surface = getattr(getattr(agent, "session", None), "surface", None)
    value = getattr(surface, "replace_generation", 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _attach_compaction(agent: Agent, compaction: LoopCompaction) -> None:
    """Bind the compaction seam to one driver instance.

    :param agent: the agent to extend.
    :param compaction: the seam every hook call goes through.
    """
    try:
        agent.compaction = compaction  # type: ignore[attr-defined]
    except AttributeError as error:  # pragma: no cover - a slotted Agent cannot carry the seam
        logger.warning("cannot attach compaction to the agent: %s", error)


class AgentLoop:
    """Create and look up the agent that drives one session.

    :param store: session storage used to load agents for a known session id.
    :param llm: model runtime shared by every agent.
    :param tools: tool registry shared by every agent.
    :param pipeline: tool executor shared by every agent.
    :param prompt: system-prompt assembler shared by every agent.
    :param config: loop settings applied to newly created agents.
    :param compaction: compaction seam attached to every agent, or ``None``.
    """

    def __init__(
        self,
        *,
        store: SessionStore,
        llm: "LlmRuntime",
        tools: "ToolRegistry",
        pipeline: "ToolPipeline",
        prompt: "SystemPromptAssembler",
        config: LoopConfig,
        compaction: LoopCompaction | None = None,
        repeat_guard: Any | None = None,
        tool_filter: Callable[[Session, Any], list[Any]] | None = None,
        dynamic_prompt_provider: Callable[[Session], Any] | None = None,
        pre_step_provider: Callable[[Session, Any], Any] | None = None,
    ) -> None:
        self.store = store
        self.llm = llm
        self.tools = tools
        self.pipeline = pipeline
        self.prompt = prompt
        self.config = config
        self.compaction = compaction
        self.repeat_guard = repeat_guard
        self.tool_filter = tool_filter
        self.dynamic_prompt_provider = dynamic_prompt_provider
        self.pre_step_provider = pre_step_provider
        self._agents: dict[str, Agent] = {}

    def set_session_hooks(
        self,
        *,
        tool_filter: Callable[[Session, Any], list[Any]] | None = None,
        dynamic_prompt_provider: Callable[[Session], Any] | None = None,
        pre_step_provider: Callable[[Session, Any], Any] | None = None,
    ) -> None:
        """Attach session-aware tool filtering, dynamic prompts, and pre-step injections for all agents."""
        self.tool_filter = tool_filter
        self.dynamic_prompt_provider = dynamic_prompt_provider
        self.pre_step_provider = pre_step_provider
        for agent in self._agents.values():
            agent._tool_filter = tool_filter
            agent._dynamic_prompt_provider = dynamic_prompt_provider
            agent._pre_step_provider = pre_step_provider

    def set_compaction(self, compaction: LoopCompaction | None) -> None:
        """Attach or replace the compaction seam for every agent this loop drives.

        :param compaction: the seam, or ``None`` to disable compaction.
        """
        self.compaction = compaction

    def create_agent(
        self,
        session: Session,
        *,
        model: "LlmCallConfig | None" = None,
        prompt: "SystemPromptAssembler | None" = None,
        tools: "ToolRegistry | None" = None,
        pipeline: "ToolPipeline | None" = None,
    ) -> Agent:
        """Bind one session to a driver.

        An existing agent for the same session id is replaced, so the newest
        session object wins; use :meth:`agent_for` to reuse an agent.

        :param session: the session to drive.
        :param model: per-agent call configuration; ``None`` uses ``config.model``.
        :param prompt: optional per-agent system-prompt assembler override (used
            for delegated subagents with scoped delegation context / persona).
        :param tools: optional per-agent tool registry override (used for
            isolated presets such as ``minimal`` with a persistent shell).
        :param pipeline: optional per-agent tool pipeline override paired with
            ``tools``.
        :returns: the new agent.
        """
        agent = Agent(
            session=session,
            llm=self.llm,
            tools=tools if tools is not None else self.tools,
            pipeline=pipeline if pipeline is not None else self.pipeline,
            prompt=prompt if prompt is not None else self.prompt,
            config=self.config,
            model=model,
            repeat_guard=self.repeat_guard,
            tool_filter=self.tool_filter,
            dynamic_prompt_provider=self.dynamic_prompt_provider,
            pre_step_provider=self.pre_step_provider,
        )
        if self.compaction is not None:
            _attach_compaction(agent, self.compaction)
        return self._remember(agent)

    def _remember(self, agent: Agent) -> Agent:
        """Cache one agent under its session id.

        :param agent: the agent to cache.
        :returns: the same agent.
        """
        self._agents[agent.session.id] = agent
        return agent

    def agent_for(self, session_id: str) -> Agent:
        """Return the agent for one session, creating it when needed.

        A stored session whose tail turn never finished is repaired first, so the
        driver never replays a dangling assistant tool call.

        :param session_id: session identity.
        :returns: the live agent for that session.
        :raises SessionNotFoundError: when the session is not stored.
        """
        existing = self._agents.get(session_id)
        if existing is not None:
            return existing
        session = self.store.get(session_id)
        repair_open_turn(session)
        return self.create_agent(session)

    def forget(self, session_id: str) -> None:
        """Drop one cached agent, for example after the session was deleted.

        :param session_id: session identity.
        """
        self._agents.pop(session_id, None)

    def agents(self) -> list[Agent]:
        """List the cached agents.

        :returns: every agent this loop created and still remembers.
        """
        return list(self._agents.values())
