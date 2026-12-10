"""Compaction configuration validation and per-target budget resolution.

Port of ``packages/compaction/compaction-basic/src/config.ts``. Configuration is
validated at load and fails loud: an unknown key, a contradictory retention pair,
a non-positive integer, or a duplicate model policy raises rather than being
silently defaulted away.

Pressure is capped by both the context-window fraction and the capacity left
after the routed output reservation plus compaction headroom; retention scales
the message budget before headroom is deducted::

    message_budget   = context_window - reserved_completion_tokens
    pressure_budget  = message_budget - headroom_tokens
    threshold_tokens = floor(min(context_window * threshold_ratio, pressure_budget))
    retain_tokens    = explicit retain_tokens, else floor(message_budget * retain_ratio)

Example:
    >>> config = resolve_config({"thresholdRatio": 0.5})
    >>> config.thresholdRatio
    0.5

Deviation:
    * Configuration is a plain mapping with the TypeScript keys (``thresholdRatio``
      and friends) rather than a validated plugin schema, so the same JSON a
      deployment writes for the TypeScript harness stays usable.
    * Resolved retention is carried as two optional fields (``retainRatio`` or
      ``retainTokens``) instead of a tagged union; exactly one is always set.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

__all__ = [
    "DEFAULT_COMPACTION_RETRIES",
    "DEFAULT_HEADROOM_TOKENS",
    "DEFAULT_MAX_OVERFLOW_RETRIES",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_RETAIN_RATIO",
    "DEFAULT_THRESHOLD_RATIO",
    "ModelCompactPolicyConfig",
    "ResolvedCompactSpec",
    "ResolvedConfig",
    "ResolvedTargetPolicy",
    "TargetPressureConfigError",
    "resolve_compact_spec",
    "resolve_config",
    "resolve_target_policy",
]

DEFAULT_THRESHOLD_RATIO = 0.8
"""Default request-pressure fraction for every routed model."""

DEFAULT_RETAIN_RATIO = 0.16
"""Default verbatim-tail fraction for every routed model."""

DEFAULT_HEADROOM_TOKENS = 65_536
"""Default capacity reserved for compaction headroom."""

DEFAULT_MAX_TOKENS = 65_536
"""Default summarization generation cap, equal to the default headroom."""

DEFAULT_COMPACTION_RETRIES = 1
"""Default number of extra compaction attempts after the first."""

DEFAULT_MAX_OVERFLOW_RETRIES = 1
"""Default number of context-overflow recovery retries."""

_POLICY_KEYS = frozenset(
    {
        "thresholdRatio",
        "headroomTokens",
        "retainRatio",
        "retainTokens",
        "summarizationProvider",
        "summarizationModel",
        "maxTokens",
        "compactionRetries",
        "maxOverflowRetries",
    }
)

_CONFIG_KEYS = _POLICY_KEYS | {"modelPolicies", "auto"}

_MODEL_POLICY_KEYS = _POLICY_KEYS | {"provider", "model"}


class TargetPressureConfigError(Exception):
    """Target-specific pressure configuration failure eligible for warning suppression.

    :param target_key: exact ``provider/model`` route used as the warning key.
    :param message: actionable configuration failure detail.
    """

    def __init__(self, target_key: str, message: str) -> None:
        super().__init__(message)
        self.target_key = target_key


@dataclass
class ModelCompactPolicyConfig:
    """One exact-target partial override, as written in configuration.

    :param provider: provider route this override applies to.
    :param model: model id this override applies to.
    """

    provider: str
    model: str
    thresholdRatio: float | None = None
    headroomTokens: int | None = None
    retainRatio: float | None = None
    retainTokens: int | None = None
    summarizationProvider: str | None = None
    summarizationModel: str | None = None
    maxTokens: int | None = None
    compactionRetries: int | None = None
    maxOverflowRetries: int | None = None


@dataclass(frozen=True)
class ResolvedConfig:
    """Validated service defaults plus exact-target overrides.

    Exactly one of ``retainRatio`` and ``retainTokens`` is set.
    """

    thresholdRatio: float
    headroomTokens: int
    retainRatio: float | None = None
    retainTokens: int | None = None
    summarizationProvider: str = ""
    summarizationModel: str = ""
    maxTokens: int = DEFAULT_MAX_TOKENS
    compactionRetries: int = DEFAULT_COMPACTION_RETRIES
    maxOverflowRetries: int = DEFAULT_MAX_OVERFLOW_RETRIES
    modelPolicies: tuple[ModelCompactPolicyConfig, ...] = ()
    auto: bool = True


@dataclass(frozen=True)
class ResolvedTargetPolicy:
    """One routed model's policy after its exact-target override is applied."""

    target: dict[str, str]
    thresholdRatio: float
    headroomTokens: int
    retainRatio: float | None = None
    retainTokens: int | None = None
    summarizationProvider: str = ""
    summarizationModel: str = ""
    maxTokens: int = DEFAULT_MAX_TOKENS
    compactionRetries: int = DEFAULT_COMPACTION_RETRIES
    maxOverflowRetries: int = DEFAULT_MAX_OVERFLOW_RETRIES


@dataclass(frozen=True)
class ResolvedCompactSpec:
    """Concrete token budgets derived from one model's capacity."""

    target: dict[str, str]
    contextWindow: int
    thresholdRatio: float
    thresholdTokens: int
    retainTokens: int
    summarizationProvider: str
    summarizationModel: str
    maxTokens: int
    compactionRetries: int
    maxOverflowRetries: int


def resolve_config(config: dict[str, Any] | None = None) -> ResolvedConfig:
    """Resolve and validate service defaults plus exact-target partial overrides.

    :param config: untrusted configuration using the TypeScript key names.
    :returns: the validated configuration.
    :raises ValueError: on unknown keys, contradictory or non-positive fields, a
        duplicated model policy, or retention at or above the threshold ratio.
    """
    source = dict(config or {})
    _validate_keys(source, _CONFIG_KEYS, "BasicCompactionConfig")
    _validate_policy(source, "BasicCompactionConfig")
    if "auto" in source and not isinstance(source["auto"], bool):
        raise ValueError("BasicCompactionConfig: auto must be a boolean")

    headroom = source.get("headroomTokens", DEFAULT_HEADROOM_TOKENS)
    max_tokens = source.get("maxTokens", headroom)
    _assert_positive_integer(
        "BasicCompactionConfig.maxTokens (explicit or from headroomTokens)", max_tokens
    )
    threshold_ratio = source.get("thresholdRatio", DEFAULT_THRESHOLD_RATIO)
    retention = _resolve_retention(source, (DEFAULT_RETAIN_RATIO, None))
    _validate_ratio_retention(threshold_ratio, retention, "BasicCompactionConfig")

    policies = _resolve_model_policies(source.get("modelPolicies"))
    for index, policy in enumerate(policies):
        if policy.maxTokens is None and "maxTokens" not in source and policy.headroomTokens is not None:
            policy.maxTokens = policy.headroomTokens
        _assert_positive_integer(
            f"BasicCompactionConfig: modelPolicies[{index}].maxTokens (explicit or from headroomTokens)",
            policy.maxTokens if policy.maxTokens is not None else max_tokens,
        )
        policy_retention = _resolve_retention(policy, retention)
        _validate_ratio_retention(
            policy.thresholdRatio if policy.thresholdRatio is not None else threshold_ratio,
            policy_retention,
            f"BasicCompactionConfig: modelPolicies[{index}]",
        )

    return ResolvedConfig(
        thresholdRatio=threshold_ratio,
        headroomTokens=headroom,
        retainRatio=retention[0],
        retainTokens=retention[1],
        summarizationProvider=source.get("summarizationProvider", ""),
        summarizationModel=source.get("summarizationModel", ""),
        maxTokens=max_tokens,
        compactionRetries=source.get("compactionRetries", DEFAULT_COMPACTION_RETRIES),
        maxOverflowRetries=source.get("maxOverflowRetries", DEFAULT_MAX_OVERFLOW_RETRIES),
        modelPolicies=tuple(policies),
        auto=source.get("auto", True),
    )


def resolve_target_policy(config: ResolvedConfig, target: dict[str, str]) -> ResolvedTargetPolicy:
    """Merge the exact provider/model override over the validated default policy.

    :param config: validated service defaults and the override table.
    :param target: exact durable ``{"provider", "model"}`` route to match.
    :returns: the merged policy before model-capacity scaling.
    """
    provider = target.get("provider", "")
    model = target.get("model", "")
    override = next(
        (
            policy
            for policy in config.modelPolicies
            if policy.provider == provider and policy.model == model
        ),
        None,
    )
    inherited = (config.retainRatio, config.retainTokens)

    def pick(name: str) -> Any:
        """Read one override field, or ``None`` when this route has no override.

        :param name: override field name.
        :returns: the override value, or ``None``.
        """
        if override is None:
            return None
        return getattr(override, name)

    def pick_or(name: str, fallback: Any) -> Any:
        """Read one override field or fall back to the resolved default.

        :param name: override field name.
        :param fallback: value used when the override omits the field.
        :returns: the effective value.
        """
        value = pick(name)
        return fallback if value is None else value

    retention = _resolve_retention_from(pick("retainRatio"), pick("retainTokens"), inherited)
    return ResolvedTargetPolicy(
        target={"provider": provider, "model": model},
        thresholdRatio=pick_or("thresholdRatio", config.thresholdRatio),
        headroomTokens=pick_or("headroomTokens", config.headroomTokens),
        retainRatio=retention[0],
        retainTokens=retention[1],
        summarizationProvider=pick_or("summarizationProvider", config.summarizationProvider),
        summarizationModel=pick_or("summarizationModel", config.summarizationModel),
        maxTokens=pick_or("maxTokens", config.maxTokens),
        compactionRetries=pick_or("compactionRetries", config.compactionRetries),
        maxOverflowRetries=pick_or("maxOverflowRetries", config.maxOverflowRetries),
    )


def resolve_compact_spec(
    policy: ResolvedTargetPolicy, context_window: int, reserved_completion_tokens: int
) -> ResolvedCompactSpec:
    """Scale one routed policy into concrete token budgets for its model capacity.

    :param policy: merged policy for the exact routed target.
    :param context_window: positive adapter-owned capacity for that target.
    :param reserved_completion_tokens: output tokens one routed request reserves.
    :returns: the pressure and retention budgets.
    :raises TargetPressureConfigError: when the capacity cannot hold both budgets.
    """
    target_key = f"{policy.target.get('provider')}/{policy.target.get('model')}"
    if not isinstance(context_window, int) or isinstance(context_window, bool) or context_window <= 0:
        raise TargetPressureConfigError(
            target_key,
            f"BasicCompactionConfig: contextWindow ({context_window}) must be a positive integer",
        )
    if (
        not isinstance(reserved_completion_tokens, int)
        or isinstance(reserved_completion_tokens, bool)
        or reserved_completion_tokens < 0
    ):
        raise TargetPressureConfigError(
            target_key,
            f"BasicCompactionConfig: reservedCompletionTokens ({reserved_completion_tokens}) "
            "must be a non-negative integer",
        )
    message_budget = context_window - reserved_completion_tokens
    if message_budget <= 0:
        raise TargetPressureConfigError(
            target_key,
            f"compaction-basic: {target_key} reserves {reserved_completion_tokens} completion tokens "
            f"of its {context_window}-token context window, leaving no message budget; configure "
            "the adapter model's contextWindow above the effective request maxTokens",
        )
    pressure_budget = message_budget - policy.headroomTokens
    if pressure_budget <= 0:
        raise TargetPressureConfigError(
            target_key,
            f"compaction-basic: {target_key} reserves {reserved_completion_tokens} completion tokens "
            f"and {policy.headroomTokens} headroom tokens of its {context_window}-token context "
            "window, leaving no pressure budget; reduce the effective request maxTokens or "
            "compaction headroomTokens, or configure a larger adapter model contextWindow",
        )
    threshold_tokens = math.floor(
        min(context_window * policy.thresholdRatio, pressure_budget)
    )
    retain_tokens = (
        policy.retainTokens
        if policy.retainTokens is not None
        else math.floor(message_budget * (policy.retainRatio or 0.0))
    )
    if retain_tokens >= threshold_tokens:
        raise TargetPressureConfigError(
            target_key,
            f"BasicCompactionConfig: {policy.target.get('provider')}/{policy.target.get('model')} "
            f"retainTokens ({retain_tokens}) must be less than threshold tokens {threshold_tokens}",
        )
    return ResolvedCompactSpec(
        target=dict(policy.target),
        contextWindow=context_window,
        thresholdRatio=policy.thresholdRatio,
        thresholdTokens=threshold_tokens,
        retainTokens=retain_tokens,
        summarizationProvider=policy.summarizationProvider,
        summarizationModel=policy.summarizationModel,
        maxTokens=policy.maxTokens,
        compactionRetries=policy.compactionRetries,
        maxOverflowRetries=policy.maxOverflowRetries,
    )


def _resolve_retention(source: Any, fallback: tuple[float | None, int | None]) -> tuple[float | None, int | None]:
    """Choose an explicit retention form or inherit the already-resolved fallback.

    :param source: mapping or model carrying optional retention fields.
    :param fallback: resolved retention to inherit.
    :returns: the ``(retainRatio, retainTokens)`` pair.
    """
    retain_tokens = _read(source, "retainTokens")
    if retain_tokens is not None:
        return (None, retain_tokens)
    retain_ratio = _read(source, "retainRatio")
    if retain_ratio is not None:
        return (retain_ratio, None)
    return fallback


def _resolve_retention_from(
    retain_ratio: float | None, retain_tokens: int | None, fallback: tuple[float | None, int | None]
) -> tuple[float | None, int | None]:
    """Choose an override's explicit retention form or inherit the default one.

    :param retain_ratio: override ratio, when set.
    :param retain_tokens: override token budget, when set.
    :param fallback: resolved default retention.
    :returns: the ``(retainRatio, retainTokens)`` pair.
    """
    if retain_tokens is not None:
        return (None, retain_tokens)
    if retain_ratio is not None:
        return (retain_ratio, None)
    return fallback


def _read(source: Any, key: str) -> Any:
    """Read one optional configuration field from a mapping or a model.

    :param source: mapping or model.
    :param key: field name.
    :returns: the field value, or ``None`` when absent.
    """
    if isinstance(source, dict):
        return source.get(key)
    return getattr(source, key, None)


def _validate_ratio_retention(
    threshold_ratio: float, retention: tuple[float | None, int | None], name: str
) -> None:
    """Reject a capacity-independent retention conflict at load.

    :param threshold_ratio: resolved pressure ratio for the same scope.
    :param retention: resolved ``(retainRatio, retainTokens)`` pair.
    :param name: scope label used in the diagnostic.
    :raises ValueError: when the retained ratio is not below the threshold ratio.
    """
    retain_ratio, _ = retention
    if retain_ratio is not None and retain_ratio >= threshold_ratio:
        raise ValueError(
            f"{name}: retainRatio ({retain_ratio}) must be less than "
            f"the resolved thresholdRatio ({threshold_ratio})"
        )


def _resolve_model_policies(configured: Any) -> list[ModelCompactPolicyConfig]:
    """Validate, detach, and reject duplicate exact-target policies.

    :param configured: untrusted ``modelPolicies`` value.
    :returns: the validated overrides.
    :raises ValueError: when the value is not a list or duplicates a route.
    """
    if configured is None:
        return []
    if not isinstance(configured, list):
        raise ValueError("BasicCompactionConfig: modelPolicies must be an array")
    seen: set[tuple[str, str]] = set()
    policies: list[ModelCompactPolicyConfig] = []
    for index, entry in enumerate(configured):
        name = f"BasicCompactionConfig: modelPolicies[{index}]"
        policy = _assert_model_policy(entry, name)
        key = (policy.provider, policy.model)
        if key in seen:
            raise ValueError(
                f"BasicCompactionConfig: duplicate model policy for {policy.provider}/{policy.model}"
            )
        seen.add(key)
        policies.append(policy)
    return policies


def _assert_model_policy(source: Any, name: str) -> ModelCompactPolicyConfig:
    """Validate one untrusted exact-target override.

    :param source: untrusted value.
    :param name: scope label used in diagnostics.
    :returns: the detached override.
    :raises ValueError: when the value is not a valid policy object.
    """
    if not isinstance(source, dict):
        raise ValueError(f"{name} must be an object")
    _validate_keys(source, _MODEL_POLICY_KEYS, name)
    _assert_non_empty_string(f"{name}.provider", source.get("provider"))
    _assert_non_empty_string(f"{name}.model", source.get("model"))
    _validate_policy(source, name)
    return ModelCompactPolicyConfig(
        provider=source["provider"],
        model=source["model"],
        thresholdRatio=source.get("thresholdRatio"),
        headroomTokens=source.get("headroomTokens"),
        retainRatio=source.get("retainRatio"),
        retainTokens=source.get("retainTokens"),
        summarizationProvider=source.get("summarizationProvider"),
        summarizationModel=source.get("summarizationModel"),
        maxTokens=source.get("maxTokens"),
        compactionRetries=source.get("compactionRetries"),
        maxOverflowRetries=source.get("maxOverflowRetries"),
    )


def _validate_policy(config: Any, name: str) -> None:
    """Validate the fields common to defaults and exact-target overrides.

    :param config: mapping (or model) to validate.
    :param name: scope label used in diagnostics.
    :raises ValueError: when a field violates its declared range or pairing rule.
    """
    threshold_ratio = _read(config, "thresholdRatio")
    headroom_tokens = _read(config, "headroomTokens")
    retain_ratio = _read(config, "retainRatio")
    retain_tokens = _read(config, "retainTokens")
    max_tokens = _read(config, "maxTokens")
    compaction_retries = _read(config, "compactionRetries")
    max_overflow_retries = _read(config, "maxOverflowRetries")
    if threshold_ratio is not None:
        _assert_ratio(f"{name}.thresholdRatio", threshold_ratio)
    if headroom_tokens is not None:
        _assert_non_negative_integer(f"{name}.headroomTokens", headroom_tokens)
    if retain_ratio is not None:
        _assert_ratio(f"{name}.retainRatio", retain_ratio)
    if retain_tokens is not None:
        _assert_non_negative_integer(f"{name}.retainTokens", retain_tokens)
    if retain_ratio is not None and retain_tokens is not None:
        raise ValueError(f"{name}: retainRatio and retainTokens are mutually exclusive")
    if max_tokens is not None:
        _assert_positive_integer(f"{name}.maxTokens", max_tokens)
    if compaction_retries is not None:
        _assert_non_negative_integer(f"{name}.compactionRetries", compaction_retries)
    if max_overflow_retries is not None:
        _assert_non_negative_integer(f"{name}.maxOverflowRetries", max_overflow_retries)
    _validate_summarization_pair(config, name)


def _validate_summarization_pair(config: Any, name: str) -> None:
    """Require one scope to omit, clear, or replace the summarization target as a pair.

    :param config: mapping (or model) to validate.
    :param name: scope label used in diagnostics.
    :raises ValueError: when only one half of the pair is present.
    """
    provider = _read(config, "summarizationProvider")
    model = _read(config, "summarizationModel")
    if provider is not None and not isinstance(provider, str):
        raise ValueError(f"{name}.summarizationProvider must be a string")
    if model is not None and not isinstance(model, str):
        raise ValueError(f"{name}.summarizationModel must be a string")
    if provider is None and model is None:
        return
    if provider is None or model is None or (len(provider) == 0) != (len(model) == 0):
        raise ValueError(
            f"{name}: summarizationProvider and summarizationModel must be set together "
            "as an empty or non-empty pair"
        )


def _validate_keys(config: Any, keys: frozenset[str], name: str) -> None:
    """Reject stale or misspelled keys before defaults can hide them.

    :param config: mapping to validate.
    :param keys: accepted key set.
    :param name: scope label used in diagnostics.
    :raises ValueError: on the first unknown key.
    """
    for key in config:
        if key not in keys:
            raise ValueError(f'{name}: unknown key "{key}"')


def _assert_non_empty_string(name: str, value: Any) -> None:
    """Require one non-empty string field.

    :param name: field label used in the diagnostic.
    :param value: candidate value.
    :raises ValueError: when the value is not a non-empty string.
    """
    if not isinstance(value, str) or value == "":
        raise ValueError(f"{name} must be a non-empty string")


def _assert_positive_integer(name: str, value: Any) -> None:
    """Require one positive integer field.

    :param name: field label used in the diagnostic.
    :param value: candidate value.
    :raises ValueError: when the value is not a positive integer.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{name} ({value}) must be a positive integer")


def _assert_non_negative_integer(name: str, value: Any) -> None:
    """Require one non-negative integer field.

    :param name: field label used in the diagnostic.
    :param value: candidate value.
    :raises ValueError: when the value is not a non-negative integer.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{name} ({value}) must be a non-negative integer")


def _assert_ratio(name: str, value: Any) -> None:
    """Require one ratio in the half-open unit interval.

    :param name: field label used in the diagnostic.
    :param value: candidate value.
    :raises ValueError: when the value is not a finite number in ``(0, 1]``.
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not (0 < value <= 1):
        raise ValueError(f"{name} ({value}) must be a number in (0, 1]")
