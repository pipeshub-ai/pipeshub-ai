from dataclasses import dataclass

import pytest

from app.ai_mode.budget import STARTING_BUDGETS, UNCHANGED, EndpointBudget, budget_for


@dataclass(frozen=True)
class _Resolved:
    mode: str
    private: bool


class _Probe:
    def __init__(self, budget: EndpointBudget) -> None:
        self.budget = budget

    async def probed(self, mode: str, model_key: str | None) -> EndpointBudget:
        return self.budget


@pytest.mark.asyncio
async def test_cloud_is_unchanged_even_with_a_probe() -> None:
    probe = _Probe(EndpointBudget(100, 10, 10, 10, 1.0))
    assert await budget_for(_Resolved("cloud", False)) == UNCHANGED
    assert await budget_for(_Resolved("cloud", False), probe=probe) == UNCHANGED


@pytest.mark.asyncio
async def test_cpu_starts_from_its_row_and_a_probe_only_lowers_it() -> None:
    start = await budget_for(_Resolved("cpu", True))
    assert start == STARTING_BUDGETS["cpu"]
    lowered = await budget_for(_Resolved("cpu", True), probe=_Probe(EndpointBudget(2_000, None, 5_000, None, None)))
    assert lowered.max_prompt_tokens == 2_000
    assert lowered.history_tokens == start.history_tokens
    assert lowered.evidence_tokens == start.evidence_tokens


@pytest.mark.asyncio
async def test_an_unknown_private_mode_gets_the_strictest_budget_never_an_unbounded_one() -> None:
    assert await budget_for(_Resolved("future_mode", True)) == STARTING_BUDGETS["cpu"]
    assert await budget_for(_Resolved("future_mode", False)) == UNCHANGED


@pytest.mark.asyncio
async def test_private_rows_compact_to_a_low_water_mark_below_the_history_cap() -> None:
    for mode in ("cpu", "gpu_small"):
        row = STARTING_BUDGETS[mode]
        assert row.history_low_tokens is not None and row.history_tokens is not None
        assert row.history_low_tokens < row.history_tokens


@pytest.mark.asyncio
async def test_a_probe_that_lowers_the_history_cap_also_lowers_the_low_mark() -> None:
    probe = _Probe(EndpointBudget(None, None, 300, None, None))
    lowered = await budget_for(_Resolved("cpu", True), probe=probe)
    assert lowered.history_tokens == 300
    assert lowered.history_low_tokens is not None and lowered.history_low_tokens <= 300
