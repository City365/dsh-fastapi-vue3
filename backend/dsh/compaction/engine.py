"""Policy engine: when to compact, which target to price, and what to report.

Port of ``packages/compaction/compaction-basic/src/index.ts`` without the cordis
plumbing. Three entry points, all routed through
:func:`~dsh.compaction.region.compact_surface_region`:

* :meth:`BasicCompactionEngine.compact_if_needed` — step-boundary pressure or one
  provider-confirmed context overflow;
* :meth:`BasicCompactionEngine.compact_region` — one explicit balanced range
  during an open turn;
* :meth:`BasicCompactionEngine.compact_now` — an idle-session manual compaction
  between turns.

Example:
    >>> engine = BasicCompactionEngine(meter=meter, runtime=runtime)  # doctest: +SKIP
    >>> await engine.compact_if_needed(agent, "pressure", signal)  # doctest: +SKIP

Deviation:
    * No ``agent/pre-step`` / ``agent/request-error`` listeners, no
      ``runMaintenance`` and no answered-route projection: the caller (agent loop
      or HTTP layer) invokes the trigger methods, and the summarizer route is the
      configured one or the caller-supplied fallback.
    * ``compact_now`` checks idleness directly (``agent.status`` and an empty
      inbox) instead of reserving a maintenance slot; a request that arrives
      between the check and the transaction is the caller's race to serialize, and
      an open turn is still rejected by the durable transaction itself.
    * An optional ``flush`` callable lets a deployment checkpoint durability after
      a successful manual compaction; the port has no session store reference.
    * ``context_report`` prices the tool block with
      ``dsh.llm.token_meter.estimate.estimate_tools_tokens`` when that module is
      installed, and reports ``0`` otherwise, so the report never invents a price.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from dsh.contracts.events import EpochHeader
from dsh.core.session import Session
from dsh.compaction.config import (
    ResolvedCompactSpec,
    ResolvedConfig,
    TargetPressureConfigError,
    resolve_compact_spec,
    resolve_config,
    resolve_target_policy,
)
from dsh.compaction.region import (
    assert_no_active_compaction,
    compact_surface_region,
    select_compactable_range,
)
from dsh.compaction.summarizer import summarize_with_llm
from dsh.compaction.types import (
    CompactionResult,
    CompactionTrigger,
    ManualCompactionError,
    RegionDependencies,
)

_LOG = logging.getLogger(__name__)

__all__ = ["BasicCompactionEngine"]

_CONTEXT_WINDOW_EXCEEDED_CODE = "CONTEXT_WINDOW_EXCEEDED"
"""Provider failure code that makes a compaction retry worthwhile."""


class BasicCompactionEngine:
    """Replay-aware compaction backend driven by the conversation meter.

    :param meter: conversation meter used for pressure, retention, and pricing.
    :param runtime: model runtime providing ``stream`` and ``resolve_model``.
    :param config: raw configuration mapping, or an already resolved config.
    :param resolve_model_info: optional resolver override ``(provider, model) ->
        info`` used in place of ``runtime.resolve_model``.
    :param pruner: optional model-free tool-result pruner tried before a summary.
    :param flush: optional durability checkpoint awaited after a manual commit.
    :param context_limit_tokens: operator ceiling on the window this engine
        budgets against. A model may physically advertise more; the lower value
        wins, so pressure thresholds and the reported capacity both reflect what
        the deployment is willing to send per request.
    """

    def __init__(
        self,
        *,
        meter: Any,
        runtime: Any,
        config: dict[str, Any] | ResolvedConfig | None = None,
        resolve_model_info: Callable[[str, str], Any] | None = None,
        pruner: Any = None,
        flush: Callable[[Session], Awaitable[None]] | None = None,
        context_limit_tokens: int | None = None,
    ) -> None:
        self.meter = meter
        self.runtime = runtime
        self.config = config if isinstance(config, ResolvedConfig) else resolve_config(config or {})
        self._resolve_model_info = resolve_model_info
        self.pruner = pruner
        self._flush = flush
        self.context_limit_tokens = context_limit_tokens
        self._warned_pressure_targets: set[str] = set()

    def _effective_window(self, advertised: Any) -> int | None:
        """Cap one adapter-declared window at the operator ceiling.

        :param advertised: the model's own ``contextWindow``, when it declares one.
        :returns: the budgeted window, or ``None`` when neither value is usable.
        """
        if not isinstance(advertised, int) or advertised <= 0:
            return None
        limit = self.context_limit_tokens
        if not isinstance(limit, int) or limit <= 0:
            return advertised
        return min(advertised, limit)


    # -- entry points -----------------------------------------------------

    async def compact_if_needed(
        self, agent: Any, trigger: CompactionTrigger, signal: Any = None
    ) -> CompactionResult | None:
        """Consider automatic compaction for one explicit trigger.

        :param agent: agent context owning the session surface.
        :param trigger: normal pressure or provider-confirmed context overflow.
        :param signal: cancellation event forwarded to summarization.
        :returns: the compaction result, or ``None`` when nothing was compacted.
        :raises TargetPressureConfigError: when the routed target cannot be priced.
        """
        session = agent.session
        header = session.request_header()
        if header is None or _target_of(header) is None:
            return None
        if trigger == "pressure":
            # If the agent has switched to a different model not yet committed to
            # request/header, defer to compact_for_model_switch (target window)
            # instead of pricing against the stale old header.
            current_reader = getattr(agent, "current_model", None)
            if callable(current_reader):
                active = current_reader()
                cur_p = getattr(active, "provider", None)
                cur_m = getattr(active, "model", None)
                prev_target = _target_of(header)
                if (
                    isinstance(cur_p, str)
                    and cur_p
                    and isinstance(cur_m, str)
                    and cur_m
                    and prev_target is not None
                    and (prev_target["provider"] != cur_p or prev_target["model"] != cur_m)
                ):
                    return None
            return await self._compact_pressure(agent, header, signal, require_below_threshold=False)
        if trigger == "context-overflow":
            if self.pruner is not None:
                self.pruner.prune_session(session)
            measurement = self.meter.measure(session)
            selected = select_compactable_range(session, measurement, 0)
            if selected is None:
                return None
            return await self.compact_region(selected[0], selected[1], agent, signal=signal)
        raise ValueError(f"unknown compaction trigger {trigger!r}")

    async def compact_for_model_switch(
        self,
        agent: Any,
        target_config: Any,
        signal: Any = None,
        *,
        owner: Any = "current-turn",
    ) -> CompactionResult | None:
        """Compact history against ``target_config``'s context window before committing a model switch.

        1:1 port of DeepSeek Harness 0.2.2-rc.5 ``compaction-basic/src/index.ts:183-203``:
        prices the proposed header ``{...previous, config: target_config}`` with
        ``require_below_threshold=True``; on failure raises
        ``HarnessError(..., "MODEL_SWITCH_COMPACTION_FAILED")`` so the caller preserves
        the previous request model.
        """
        from dsh.contracts.errors import HarnessError

        if signal is not None and getattr(signal, "is_set", lambda: False)():
            return None
        session = agent.session
        previous = session.request_header()
        if previous is None:
            return None
        prev_target = _target_of(previous)
        if isinstance(target_config, dict):
            cfg_dict = dict(target_config)
        elif hasattr(target_config, "model_dump"):
            cfg_dict = target_config.model_dump(mode="json", by_alias=True, exclude_none=True)
        else:
            cfg_dict = {
                "provider": getattr(target_config, "provider", ""),
                "model": getattr(target_config, "model", ""),
            }
        provider = cfg_dict.get("provider")
        model = cfg_dict.get("model")
        if not isinstance(provider, str) or not provider or not isinstance(model, str) or not model:
            return None
        if prev_target is not None and prev_target["provider"] == provider and prev_target["model"] == model:
            return None

        proposed_header = EpochHeader(config=cfg_dict, tools=previous.tools)
        try:
            return await self._compact_pressure(
                agent,
                proposed_header,
                signal,
                require_below_threshold=True,
                owner=owner,
            )
        except Exception as error:
            if signal is not None and getattr(signal, "is_set", lambda: False)():
                raise
            raise HarnessError(
                f"Cannot switch to {provider}/{model}: context compaction failed: {error}. "
                "The previous request model is preserved; retry or select a model with a larger context window.",
                "MODEL_SWITCH_COMPACTION_FAILED",
            ) from error

    async def compact_region(
        self, start: int, end: int, agent: Any, *, signal: Any = None, owner: Any = "current-turn"
    ) -> CompactionResult:
        """Compact one inclusive positional range during an open turn or maintenance.

        :param start: inclusive first surface-node seq.
        :param end: inclusive last surface-node seq.
        :param agent: owner of the target session.
        :param signal: optional cancellation event.
        :param owner: ``"current-turn"`` during a turn or ``None`` during idle maintenance.
        :returns: the successful durable compaction result.
        """
        flush = None if (owner != None or self._flush is None) else (lambda: self._flush(agent.session))  # noqa: E711
        return await compact_surface_region(
            self._region_dependencies(),
            agent.session,
            start,
            end,
            agent,
            owner=owner,
            stability="whole-surface" if owner is not None else "selected-span",
            flush=flush,
            signal=signal,
        )

    async def compact_now(
        self, agent: Any, signal: Any = None, source_command_id: str | None = None
    ) -> CompactionResult | None:
        """Force one useful idle-session compaction between turns.

        1:1 port of DeepSeek Harness 0.2.2-rc.5 ``compaction-basic/src/index.ts:407-459``:
        runs inside ``agent.run_maintenance(...)`` so concurrent prompts queue and
        defer their next turn until maintenance completes.

        :param agent: idle agent whose history should be compacted.
        :param signal: cancellation scoped to this request.
        :param source_command_id: initiating command identity, for correlation.
        :returns: the compaction result, or ``None`` when no useful range exists.
        :raises ManualCompactionError: with code ``busy`` or ``cancelled``.
        """
        if signal is not None and getattr(signal, "is_set", lambda: False)():
            raise ManualCompactionError("cancelled", "manual compaction was cancelled before it started")

        async def _execute(agent_signal: Any) -> CompactionResult | None:
            combined = agent_signal
            if signal is not None and agent_signal is not None:
                import asyncio

                merged = asyncio.Event()
                if signal.is_set() or agent_signal.is_set():
                    merged.set()

                async def _watch(src: asyncio.Event) -> None:
                    await src.wait()
                    merged.set()

                watchers = [asyncio.create_task(_watch(signal)), asyncio.create_task(_watch(agent_signal))]
                combined = merged
            else:
                watchers = []
                combined = signal or agent_signal

            try:
                if combined is not None and getattr(combined, "is_set", lambda: False)():
                    raise ManualCompactionError("cancelled", "manual compaction was cancelled")
                session = agent.session
                selected = select_compactable_range(session, self.meter.measure(session), 0)
                if selected is None:
                    return None
                flush = None if self._flush is None else lambda: self._flush(session)
                return await compact_surface_region(
                    self._region_dependencies(),
                    session,
                    selected[0],
                    selected[1],
                    agent,
                    owner=None,
                    stability="selected-span",
                    flush=flush,
                    source_command_id=source_command_id,
                    signal=combined,
                )
            except ManualCompactionError:
                raise
            except Exception as error:
                if agent_signal is not None and getattr(agent_signal, "is_set", lambda: False)():
                    raise ManualCompactionError("cancelled", "manual compaction was cancelled") from error
                if signal is not None and getattr(signal, "is_set", lambda: False)():
                    raise ManualCompactionError("cancelled", "manual compaction was cancelled") from error
                raise
            finally:
                for task in watchers:
                    task.cancel()

        run_maintenance = getattr(agent, "run_maintenance", None)
        if callable(run_maintenance):
            try:
                return await run_maintenance(_execute)
            except RuntimeError as error:
                raise ManualCompactionError(
                    "busy", "manual compaction requires an idle agent with no waking queued work"
                ) from error

        # Fallback for minimal test doubles without run_maintenance
        status = getattr(agent.status, "value", agent.status)
        inbox = getattr(agent, "inbox", None)
        if status != "idle" or (inbox is not None and inbox.has_pending):
            raise ManualCompactionError(
                "busy", "manual compaction requires an idle agent with no waking queued work"
            )
        return await _execute(None)

    # -- reporting --------------------------------------------------------

    def note_pressure_failure(self, error: BaseException) -> bool:
        """Report whether one pressure failure deserves its first warning.

        A ``TargetPressureConfigError`` names one exact route; the same target
        failing again is the same misconfiguration and is suppressed.

        :param error: the failure the caller is about to log.
        :returns: ``True`` when the caller should warn.
        """
        if not isinstance(error, TargetPressureConfigError):
            return True
        if error.target_key in self._warned_pressure_targets:
            return False
        self._warned_pressure_targets.add(error.target_key)
        return True

    def context_report(self, session: Session) -> dict[str, Any]:
        """Describe current context pressure for the wire.

        :param session: session to measure.
        :returns: revision, pressure, budgets, priced nodes, and a breakdown.
        """
        header = session.request_header()
        measurement = self.meter.measure(session, header)
        nodes = [
            {
                "seq": getattr(node, "seq", 0),
                "tokens": int(getattr(node, "tokens", 0)),
                "heuristicTokens": int(getattr(node, "heuristic_tokens", 0)),
            }
            for node in (getattr(measurement, "nodes", ()) or ())
        ]

        pressure: int | None = None
        context_window: int | None = None
        context_pressure = getattr(self.meter, "context_pressure", None)
        if callable(context_pressure):
            try:
                measured = context_pressure(session)
            except Exception:  # noqa: BLE001 - a report never fails the request that asked for it
                _LOG.debug("context pressure unavailable", exc_info=True)
                measured = None
            pressure = getattr(measured, "pressure_tokens", None)
            context_window = getattr(measured, "context_window", None)

        target = None if header is None else _target_of(header)
        info: Any = None
        if context_window is None and target is not None:
            try:
                info = self._model_info(target)
            except Exception:  # noqa: BLE001 - an unknown route only removes an optional budget
                info = None
            context_window = getattr(getattr(info, "context", None), "contextWindow", None)
        context_window = self._effective_window(context_window) or context_window

        threshold: int | None = None
        retain: int | None = None
        if target is not None and isinstance(context_window, int):
            try:
                spec = resolve_compact_spec(
                    resolve_target_policy(self.config, target),
                    context_window,
                    _reserved_completion_tokens(header, getattr(info, "defaultMaxTokens", None)),
                )
                threshold, retain = spec.thresholdTokens, spec.retainTokens
            except TargetPressureConfigError:
                threshold, retain = None, None

        breakdown = {"system": 0, "tools": _tools_tokens(header), "messages": 0, "toolResults": 0}
        surface_nodes = session.surface.nodes
        for seq, priced in zip(surface_nodes, nodes):
            event = session.event_at(seq)
            event_type = getattr(event, "type", None)
            if event_type == "tool/result":
                breakdown["toolResults"] += priced["tokens"]
            elif event_type == "system/message" and seq == surface_nodes[0]:
                breakdown["system"] += priced["tokens"]
            else:
                breakdown["messages"] += priced["tokens"]

        return {
            "logRevision": int(getattr(measurement, "log_revision", session.last_seq + 1)),
            "pressureTokens": pressure,
            "contextWindow": context_window,
            "thresholdTokens": threshold,
            "retainTokens": retain,
            "surfaceTokens": int(getattr(measurement, "surface_tokens", 0)),
            "totalTokens": int(getattr(measurement, "total_tokens", 0)),
            "baseline": {
                "kind": getattr(measurement, "baseline_kind", "none"),
                "tokens": int(getattr(measurement, "baseline_tokens", 0)),
            },
            "nodes": nodes,
            "breakdown": breakdown,
        }

    # -- internals --------------------------------------------------------

    def _region_dependencies(self) -> RegionDependencies:
        """Bind the meter, summarizer, and recovery hook for one transaction.

        :returns: the transaction collaborators.
        """
        from dsh.core.image_offload import recover_summary_images

        return RegionDependencies(
            meter=self.meter,
            summarize=self._summarize,
            recover=recover_summary_images,
        )

    async def _summarize(self, input_: Any, agent: Any, signal: Any = None) -> Any:
        """Summarize one replayed conversation prefix.

        :param input_: the replayed conversation prefix to condense.
        :param agent: agent supplying the session history and fallback route.
        :param signal: optional cancellation event.
        :returns: safe text summary blocks and the exact call envelope.
        """
        session = agent.session
        header = session.request_header()
        conversation = None if header is None else _target_of(header)
        if conversation is None:
            conversation = _complete_route(getattr(agent, "options", None))
        policy = (
            self.config
            if conversation is None
            else resolve_target_policy(self.config, conversation)
        )
        return await summarize_with_llm(self.runtime, policy, input_, agent, conversation, signal)

    async def _compact_pressure(
        self,
        agent: Any,
        header: EpochHeader,
        signal: Any,
        require_below_threshold: bool,
        *,
        owner: Any = "current-turn",
    ) -> CompactionResult | None:
        """Price the proposed header and compact until it fits its threshold.

        :param agent: agent whose latest durable routed request is measured.
        :param header: the header the next request will be priced under.
        :param signal: cancellation event forwarded to summarization.
        :param require_below_threshold: whether a missing range is a failure.
        :returns: the latest compaction result, or ``None`` when nothing ran.
        :raises TargetPressureConfigError: when the target has no usable capacity.
        """
        session = agent.session
        target = _target_of(header)
        if target is None:
            return None
        policy = resolve_target_policy(self.config, target)
        measurement = self.meter.measure(session, header)
        info = self._model_info(target)
        assert_no_active_compaction(session, "automatic pressure compaction")
        target_key = f"{target['provider']}/{target['model']}"
        context = getattr(info, "context", None)
        if context is None or getattr(context, "contextWindow", None) is None:
            raise TargetPressureConfigError(
                target_key,
                f"compaction-basic: no context capacity for {target_key}; "
                "configure contextWindow on that adapter model",
            )
        spec: ResolvedCompactSpec = resolve_compact_spec(
            policy,
            self._effective_window(int(context.contextWindow)) or int(context.contextWindow),
            _reserved_completion_tokens(header, getattr(info, "defaultMaxTokens", None)),
        )
        if int(getattr(measurement, "total_tokens", 0)) < spec.thresholdTokens:
            return None

        if self.pruner is not None and owner == "current-turn":
            self.pruner.prune_session(session)
            measurement = self.meter.measure(session, header)
        if int(getattr(measurement, "total_tokens", 0)) < spec.thresholdTokens:
            return None

        result: CompactionResult | None = None
        for _attempt in range(spec.compactionRetries + 1):
            selected = select_compactable_range(session, measurement, spec.retainTokens)
            if selected is None:
                if result is None and not require_below_threshold:
                    return None
                raise ValueError(
                    "no safe compaction range can reduce context below threshold "
                    f"({int(getattr(measurement, 'total_tokens', 0))} estimated tokens >= "
                    f"threshold {spec.thresholdTokens})"
                )
            result = await self.compact_region(selected[0], selected[1], agent, signal=signal, owner=owner)
            measurement = self.meter.measure(session, header)
            if int(getattr(measurement, "total_tokens", 0)) < spec.thresholdTokens:
                return result

        raise ValueError(
            f"compaction still above threshold after {spec.compactionRetries + 1} compaction attempts "
            f"({int(getattr(measurement, 'total_tokens', 0))} estimated tokens >= "
            f"threshold {spec.thresholdTokens})"
        )

    def _model_info(self, target: dict[str, str]) -> Any:
        """Resolve adapter metadata for one exact route.

        :param target: ``{"provider", "model"}`` route.
        :returns: the resolved model info.
        """
        if self._resolve_model_info is not None:
            return self._resolve_model_info(target["provider"], target["model"])
        return self.runtime.resolve_model(target["provider"], target["model"])


def _complete_route(route: Any) -> dict[str, str] | None:
    """Detach a route that names both provider and model.

    :param route: mapping, model, or ``None`` carrying optional route fields.
    :returns: the complete ``{"provider", "model"}`` route, or ``None``.
    """
    if route is None:
        return None
    provider = (
        route.get("provider") if isinstance(route, dict) else getattr(route, "provider", None)
    )
    model = route.get("model") if isinstance(route, dict) else getattr(route, "model", None)
    if not provider or not model:
        return None
    return {"provider": provider, "model": model}


def _target_of(header: EpochHeader) -> dict[str, str] | None:
    """Resolve the exact provider/model durably routed for the latest request.

    :param header: the header in force.
    :returns: the complete route, or ``None``.
    """
    return _complete_route(getattr(header, "config", None))


def _reserved_completion_tokens(header: EpochHeader | None, default_max_tokens: int | None) -> int:
    """Read the output tokens the routed request reserves.

    :param header: the header in force.
    :param default_max_tokens: adapter per-request default, when the header omits one.
    :returns: the reserved completion tokens, or ``0`` when none is declared.
    """
    config = None if header is None else getattr(header, "config", None)
    max_tokens = config.get("maxTokens") if isinstance(config, dict) else getattr(config, "maxTokens", None)
    if max_tokens is not None:
        return int(max_tokens)
    return int(default_max_tokens or 0)


def _tools_tokens(header: EpochHeader | None) -> int:
    """Price the header's tool declarations with the shared estimator.

    :param header: the header in force.
    :returns: the tool-block token price, or ``0`` when unavailable.
    """
    try:
        from dsh.llm.token_meter.estimate import estimate_tools_tokens
    except ImportError:
        return 0
    try:
        return int(estimate_tools_tokens(header))
    except Exception:  # noqa: BLE001 - a report never fails on a pricing edge case
        return 0
