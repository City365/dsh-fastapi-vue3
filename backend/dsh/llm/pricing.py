"""Public model pricing and cost projection.

The meter counts tokens; this module answers what they cost. Prices are the
published DeepSeek list prices in US dollars per one million tokens, kept in one
table so a deployment can read the rate it bills against.

DeepSeek bills ``deepseek-flash`` and ``deepseek-v4-pro`` on a peak/off-peak
schedule: peak hours are 01:00-04:00 and 06:00-10:00 UTC, Monday through Friday,
and every other hour costs half. The table stores the peak rate and
:func:`price_for` halves it outside peak hours, so a cost is the rate that
actually applied rather than an average of the two.

An unknown route prices as ``None`` rather than as a guess: the client renders
"—" and no number is invented for a route whose rate this table does not hold.

Deviation: the TypeScript harness reads pricing from provider-declared request
pricing and per-model configuration. This port keeps one local table keyed by
model id, because the assembled runtime exposes no price metadata and a
hard-coded route list would otherwise be scattered across consumers.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone

__all__ = [
    "DEEPSEEK_PRICES",
    "ModelPrice",
    "PER_MTOK",
    "PEAK_WINDOWS_UTC",
    "cost_of",
    "is_peak_hour",
    "price_for",
]

PER_MTOK = 1_000_000
"""Tokens per price unit."""

PEAK_WINDOWS_UTC: tuple[tuple[int, int], ...] = ((1, 4), (6, 10))
"""Published peak windows, as half-open UTC hour ranges on weekdays."""


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """One route's peak price, in USD per million tokens."""

    cache_read_per_mtok: float
    """Cached prompt input (a cache hit)."""

    cache_write_per_mtok: float
    """Cache write traffic; DeepSeek bills no separate cache-write fee."""

    input_per_mtok: float
    """Uncached prompt input (a cache miss)."""

    output_per_mtok: float
    """Generated output, reasoning tokens included."""

    off_peak_ratio: float = 1.0
    """Multiplier applied outside the peak windows; ``1.0`` for flat-rate routes."""


DEEPSEEK_PRICES: dict[str, ModelPrice] = {
    "deepseek-flash": ModelPrice(
        cache_read_per_mtok=0.006,
        cache_write_per_mtok=0.0,
        input_per_mtok=0.30,
        output_per_mtok=1.20,
        off_peak_ratio=0.5,
    ),
    "deepseek-v4-pro": ModelPrice(
        cache_read_per_mtok=0.044,
        cache_write_per_mtok=0.0,
        input_per_mtok=1.32,
        output_per_mtok=3.96,
        off_peak_ratio=0.5,
    ),
    # Retired routes stay priced so a historical session still reports a cost.
    "deepseek-chat": ModelPrice(
        cache_read_per_mtok=0.07,
        cache_write_per_mtok=0.0,
        input_per_mtok=0.27,
        output_per_mtok=1.10,
    ),
    "deepseek-reasoner": ModelPrice(
        cache_read_per_mtok=0.14,
        cache_write_per_mtok=0.0,
        input_per_mtok=0.55,
        output_per_mtok=2.19,
    ),
}
"""Published DeepSeek list prices, USD per million tokens at the peak rate.

Provider prices change; a deployment that bills at another rate replaces this
table wholesale rather than editing individual entries.
"""


def is_peak_hour(at: datetime | None = None) -> bool:
    """Whether one instant falls inside a published peak window.

    :param at: aware or naive instant; naive is read as UTC. Defaults to now.
    :returns: ``True`` during a weekday peak window, ``False`` otherwise.
    """
    moment = at or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    utc = moment.astimezone(timezone.utc)
    if utc.weekday() >= 5:
        return False
    return any(start <= utc.hour < end for start, end in PEAK_WINDOWS_UTC)


def price_for(provider: str, model: str, *, at: datetime | None = None) -> ModelPrice | None:
    """Resolve the rate that applied to one exact route.

    :param provider: provider route id, such as ``"deepseek"``.
    :param model: exact model id, such as ``"deepseek-flash"``.
    :param at: instant the request was billed at; defaults to now. Naive is UTC.
    :returns: the applicable price, or ``None`` when this table holds no rate.
    """
    if not isinstance(provider, str) or provider.lower() != "deepseek":
        return None
    if not isinstance(model, str):
        return None
    price = DEEPSEEK_PRICES.get(model)
    if price is None or price.off_peak_ratio == 1.0:
        return price
    if is_peak_hour(at):
        return price
    return replace(
        price,
        cache_read_per_mtok=price.cache_read_per_mtok * price.off_peak_ratio,
        cache_write_per_mtok=price.cache_write_per_mtok * price.off_peak_ratio,
        input_per_mtok=price.input_per_mtok * price.off_peak_ratio,
        output_per_mtok=price.output_per_mtok * price.off_peak_ratio,
    )


def cost_of(
    price: ModelPrice | None,
    *,
    input_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    output_tokens: int = 0,
) -> float | None:
    """Project one token accounting onto dollars.

    Buckets are disjoint: ``input_tokens`` is uncached prompt input only, so
    cache traffic is priced by its own rate and never also at the input rate.

    :param price: the route's price, or ``None`` when the route is unpriced.
    :param input_tokens: uncached prompt tokens.
    :param cache_read_tokens: cached prompt tokens that were read.
    :param cache_write_tokens: prompt tokens written to the cache.
    :param output_tokens: generated tokens.
    :returns: the cost in USD, or ``None`` for an unpriced route.
    """
    if price is None:
        return None
    total = (
        input_tokens * price.input_per_mtok
        + cache_read_tokens * price.cache_read_per_mtok
        + cache_write_tokens * price.cache_write_per_mtok
        + output_tokens * price.output_per_mtok
    )
    return total / PER_MTOK
