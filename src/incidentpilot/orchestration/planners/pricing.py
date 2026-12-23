"""Estimated per-token prices (USD per million tokens) used for the per-run cost cap.

Source: Anthropic model table as bundled with the Claude API reference in Claude Code (cached 2026-11-03).
Input/output/cache-read prices are as published there; cache *writes* use the documented 1.25x input multiplier for
the default 5-minute TTL. These are estimates for budgeting — the provider invoice is authoritative. Unknown models
return ``None`` and cost is reported as unavailable (the token cap still applies).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float

    @property
    def cache_write(self) -> float:
        return self.input * 1.25


PRICES: dict[str, Price] = {
    "claude-opus-5-5": Price(input=4.00, output=20.00, cache_read=0.20),
    "claude-sonnet-5-5": Price(input=2.00, output=10.00, cache_read=0.10),
    "claude-fable-5-2": Price(input=8.00, output=40.00, cache_read=0.20),
}


def estimate_cost(model: str, input_tokens: int, output_tokens: int, cache_read: int, cache_write: int) -> float | None:
    price = PRICES.get(model)
    if price is None:
        return None
    return (
        input_tokens * price.input
        + output_tokens * price.output
        + cache_read * price.cache_read
        + cache_write * price.cache_write
    ) / 1_000_000
