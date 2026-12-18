"""Prompt-cache pricing: reads at the model's read price, 5-minute writes at 1.25x input, 1-hour writes at 2x.

An hour-long cache entry costs twice the input price to write (Anthropic, Bedrock). Pricing every write at the
5-minute rate under-priced a ``PIPESHUB_PROMPT_CACHE_TTL=1h`` deployment's writes by 37.5%.
"""

from __future__ import annotations

import pytest

from harness_core.access.spend import usage_spend
from harness_core.kernel.budget import pricing
from harness_core.kernel.budget.pricing import get_pricing
from harness_core.kernel.budget.tracker import BudgetTracker
from harness_core.kernel.core.responses import TokenUsage

M = 1_000_000
# 1.4M prompt tokens: 1M read from the cache, 300K written (200K of them for an hour), 100K uncached.
_USAGE = TokenUsage(
    input_tokens=1_400_000, cache_read_tokens=M, cache_write_tokens=300_000, cache_write_1h_tokens=200_000,
    cache_reported=True,
)


def _cost(model: str) -> float:
    return get_pricing(model).cost_usd(
        _USAGE.input_tokens, 0, _USAGE.cache_read_tokens, _USAGE.cache_write_tokens,
        cache_write_1h_tokens=_USAGE.cache_write_1h_tokens,
    )


def check_prices() -> None:
    # Opus 5.5: $4 input, reads at its listed $0.20 (5%), 5m writes 1.25x = $5, 1h writes 2x = $8.
    assert _cost("claude-opus-5-5") == pytest.approx(0.1 * 4 + 1.0 * 0.20 + 0.1 * 5 + 0.2 * 8)
    # A model the table does not know: $3 input, reads at 10%, writes 1.25x and 2x.
    assert _cost("some-local-model") == pytest.approx(0.1 * 3 + 1.0 * 0.30 + 0.1 * 3.75 + 0.2 * 6)


def test_one_hour_writes_cost_twice_the_input_price() -> None:
    check_prices()


def test_writes_without_the_hour_split_stay_at_the_five_minute_rate() -> None:
    assert get_pricing("claude-opus-5-5").cost_usd(400_000, 0, 0, 300_000) == pytest.approx(0.1 * 4 + 0.3 * 5)


def test_input_cost_multiple() -> None:
    multiple = get_pricing("claude-opus-5-5").input_cost_multiple(_USAGE)
    assert multiple == pytest.approx(2.7 / (1.4 * 4))
    assert get_pricing("claude-opus-5-5").input_cost_multiple(TokenUsage(input_tokens=10, cache_reported=True)) == 1.0
    # Unknown cache counts or no input: no multiple, never a made-up 1.0.
    assert get_pricing("claude-opus-5-5").input_cost_multiple(TokenUsage(input_tokens=10)) is None
    assert get_pricing("claude-opus-5-5").input_cost_multiple(TokenUsage(cache_reported=True)) is None


async def test_spend_and_budget_price_the_hour() -> None:
    expected = 0.1 * 4 + 1.0 * 0.20 + 0.1 * 5 + 0.2 * 8
    assert usage_spend(_USAGE, "claude-opus-5-5", charges_usd=True).usd_micros == round(expected * M)
    tracker = BudgetTracker(model="claude-opus-5-5")
    await tracker.record_turn(
        _USAGE.input_tokens, 0, _USAGE.cache_read_tokens, _USAGE.cache_write_tokens,
        cache_write_1h_tokens=_USAGE.cache_write_1h_tokens,
    )
    assert (await tracker.snapshot()).cost_usd == pytest.approx(expected)


def test_mutant_hour_priced_as_five_minutes_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pricing, "CACHE_WRITE_1H_MULTIPLIER", pricing.CACHE_WRITE_MULTIPLIER)
    with pytest.raises(AssertionError):
        check_prices()
